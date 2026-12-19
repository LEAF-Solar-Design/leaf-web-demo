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


# --------------------------------------------------------------------------- #
# S5: UI-only tool.json save route invariants (tenancy, immutability, signing)
# --------------------------------------------------------------------------- #

_UI_SAVE_TENANT_A = "11111111-1111-4111-8111-111111111111"
_UI_SAVE_TENANT_B = "22222222-2222-4222-8222-222222222222"


def _sample_branch_manifest(name: str = "pack-panels", version: str = "1.0.0") -> dict:
    return {
        "name": name,
        "version": version,
        "description": "Pack solar tracker tables inside site boundary.",
        "entry": "main.csx",
        "params": {
            "type": "object",
            "additionalProperties": False,
            "required": ["row_pitch"],
            "properties": {
                "row_pitch": {
                    "type": "integer",
                    "title": "Row pitch",
                    "description": "Center-to-center row pitch.",
                    "default": 20,
                    "minimum": 10,
                    "maximum": 50,
                },
                "setback": {
                    "type": "number",
                    "default": 5,
                    "minimum": 1,
                    "exclusiveMinimum": 0,
                    "maximum": 100,
                },
                "mode": {
                    "type": "string",
                    "enum": ["fixed", "tracker"],
                    "default": "tracker",
                },
                "tags": {
                    "type": "array",
                    "uniqueItems": True,
                    "maxItems": 5,
                    "items": {"type": "string", "enum": ["north", "south", "east"]},
                },
                "label": {
                    "type": "string",
                    "pattern": "^(a+)+$",
                },
                "boundary": {
                    "type": "string",
                    "x-leaf-pick": {"prompt": "Select boundary", "dxf": ["LWPOLYLINE"]},
                },
                "origin": {
                    "type": "array",
                    "minItems": 2,
                    "maxItems": 3,
                    "items": {"type": "number"},
                    "x-leaf-point": {"prompt": "Pick origin point"},
                },
            },
        },
        "returns": {"type": "object"},
        "capabilities": ["drawing.read", "drawing.write"],
        "hosts": {"min_release": 2023, "min_host_api": 2},
        "timeout_ms": 30000,
        "idempotent": True,
        "provenance": {
            "author": "agent",
            "session": "sess-ui-save-test",
            "created": "2026-12-18T00:00:00Z",
            "modified": "2026-12-18T00:00:00Z",
        },
        "review": {"status": "unreviewed"},
    }


@pytest.fixture
def ui_save_env(tmp_path, monkeypatch):
    import copy
    import deps
    import entitlements
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from branch_tools import online_signer
    from routers import author as author_router

    gitdir = tmp_path / "git"
    gitdir.mkdir()
    tools_dir = tmp_path / "tenant-tools"
    tools_dir.mkdir()
    pem = tmp_path / "signer.pem"
    online_signer.generate_local_signer(pem, tmp_path / "keyring.json")

    def init_tenant_repo(tid: str) -> tuple[Path, str]:
        work = tmp_path / f"work-{tid}"
        work.mkdir()
        _git(work, "init", "-q", "-b", "main")
        _registry(work, [])
        _git(work, "add", "-A")
        _git(work, "commit", "-q", "-m", "empty catalog")
        base_sha = _git(work, "rev-parse", "HEAD")
        bare = gitdir / f"{tid}.git"
        _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
        _git(work, "push", "-q", str(bare), "main")
        return bare, base_sha

    bare_a, base_a = init_tenant_repo(_UI_SAVE_TENANT_A)
    bare_b, base_b = init_tenant_repo(_UI_SAVE_TENANT_B)

    store = SQLiteCustomizationStore(tmp_path / "customization.db")
    service = CustomizationService(store)

    def stage_branch_build(
        tid: str, bare: Path, base_sha: str, author_subject: str, manifest: dict,
        main_csx: bytes, lib_csx: bytes,
    ):
        work = tmp_path / f"stage-{uuid4().hex[:8]}"
        work.mkdir()
        _git(work, "clone", "-q", str(bare), ".")
        _git(work, "checkout", "-q", base_sha)
        pkg = work / "branch-tools" / manifest["name"]
        (pkg / "lib").mkdir(parents=True)
        (pkg / "tool.json").write_bytes((json.dumps(manifest, indent=2) + "\n").encode("utf-8"))
        (pkg / "main.csx").write_bytes(main_csx)
        (pkg / "lib" / "helper.csx").write_bytes(lib_csx)
        _git(work, "add", "-A")
        _git(work, "commit", "-q", "-m", f"stage {manifest['name']}")
        staged_sha = _git(work, "rev-parse", "HEAD")
        csid = str(uuid4())
        _git(work, "push", "-q", str(bare), f"{staged_sha}:refs/leaf/changes/{csid}")
        digest = hashlib.sha256(_blob(bare, f"{base_sha}:registry.json")).hexdigest()
        key = f"seed-{csid}"
        row = store.create_change_set(
            tenant_id=tid, idempotency_key=key, base_commit=base_sha,
            desired_platform_release=RELEASE, workspace_contract_digest=CONTRACT_DIGEST,
            author_subject=author_subject, change_set_id=csid, tool_target="branch",
        )
        row = store.transition(
            tenant_id=tid, change_set_id=row.change_set_id, next_state=ChangeState.STAGING,
            expected_version=row.version, idempotency_key=f"staging:{key}",
            expected_state=ChangeState.CREATED,
        )
        return store.record_staged(
            tenant_id=tid, change_set_id=row.change_set_id, expected_version=row.version,
            idempotency_key=f"staged:{key}", staged_commit=staged_sha, catalog_digest=digest,
            platform_release=RELEASE, workspace_contract_digest=CONTRACT_DIGEST,
        )

    main_bytes = b'#load "lib/helper.csx"\nreturn Helper.Run();\n'
    lib_bytes = b"static class Helper { public static object Run() => new { ok = true }; }\n"
    manifest = _sample_branch_manifest()
    parent_a = stage_branch_build(_UI_SAVE_TENANT_A, bare_a, base_a, "auth0|owner-a", manifest, main_bytes, lib_bytes)

    monkeypatch.setenv("LEAF_TENANT_GIT_DIR", str(gitdir))
    monkeypatch.setenv("LEAF_TENANT_TOOLS_DIR", str(tools_dir))
    monkeypatch.setenv("LEAF_OFFLINE_MODE", "1")
    monkeypatch.setenv("LEAF_TOOL_SIGNER_KEY_FILE", str(pem))
    monkeypatch.delenv("LEAF_TOOL_SIGNER_KMS_KEY_ID", raising=False)
    monkeypatch.delenv("LEAF_AUTHOR_HARNESS_URL", raising=False)
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(author_router, "customization_enabled", lambda *_a, **_k: True)
    monkeypatch.setattr(customization_service, "enabled", lambda *_a, **_k: True)
    monkeypatch.setattr(customization_service.customization_flags, "plugin_builder_enabled", lambda *_a, **_k: True)
    monkeypatch.setattr(customization_service.customization_flags, "inline_review_enabled", lambda *_a, **_k: True)
    monkeypatch.setattr(customization_service.customization_flags, "self_approval_allowed", lambda *_a, **_k: True)
    monkeypatch.setenv("LEAF_CUSTOMIZATION_CONFIRMATION_SECRET", "test-ui-save-confirmation-secret")
    monkeypatch.setattr(CustomizationService, "configured", classmethod(lambda cls: service))
    monkeypatch.setattr(service, "_publication_policy_state", staticmethod(lambda _tid: (True, False)))
    monkeypatch.setattr(entitlements, "resolve_tier", lambda _t: "pro")
    monkeypatch.setattr(entitlements, "resolve_roles", lambda _t: ([], False))
    monkeypatch.setattr(entitlements, "entitlements_for", lambda *_a, **_k: {"build": True})
    author_router._review_calls.clear()

    actor = {"tenant_id": _UI_SAVE_TENANT_A, "subject": "auth0|owner-a", "role": "owner"}
    monkeypatch.setattr(
        customization_service, "_binding",
        lambda t: TenantBinding(str(t), getattr(t, "subject", actor["subject"]), actor["role"], True),
    )

    app = FastAPI()
    app.include_router(author_router.router)
    app.dependency_overrides[deps.require_tenant] = (
        lambda: deps.TenantContext(actor["tenant_id"], subject=actor["subject"], authority_resolved=True)
    )
    client = TestClient(app)

    # Guarantee zero LLM / harness HTTP calls can ever occur during UI-only save.
    import requests

    def _no_llm(*_a, **_kw):
        raise AssertionError("unexpected LLM/harness call")

    monkeypatch.setattr(requests, "post", _no_llm)
    monkeypatch.setattr(requests.Session, "request", _no_llm)
    monkeypatch.setattr(customization_service, "_harness_config", _no_llm)
    monkeypatch.setattr(service, "_harness_stage", _no_llm)

    return SimpleNamespace(
        client=client, service=service, store=store, actor=actor,
        bare_a=bare_a, bare_b=bare_b, base_a=base_a, base_b=base_b,
        parent_a=parent_a, manifest=copy.deepcopy(manifest),
        main_bytes=main_bytes, lib_bytes=lib_bytes,
        tools_dir=tools_dir, pem=pem, stage_branch_build=stage_branch_build,
    )


def test_ui_save_happy_path_byte_identical_code_zero_model_and_canonical_signing(ui_save_env):  # perf-allow: end-to-end ui-save + review + ECDSA signing + chained publish
    import copy
    import io
    import zipfile
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from branch_tools import online_signer

    env = ui_save_env
    edited = copy.deepcopy(env.manifest)
    rp = edited["params"]["properties"]["row_pitch"]
    rp.update({
        "title": "Tracker Row Pitch",
        "description": "Distance between tracker rows.",
        "default": 24,
        "minimum": 12,
        "maximum": 48,
        "x-leaf-widget": "slider",
        "x-leaf-step": 2,
        "x-leaf-precision": 0,
        "x-leaf-unit": "ft",
    })
    edited["params"]["properties"]["setback"].update({"x-leaf-widget": "length", "x-leaf-unit": "ft"})
    edited["params"]["properties"]["mode"]["x-leaf-enum-names"] = ["Fixed Tilt", "Single-Axis Tracker"]
    edited["params"]["properties"]["mode"]["x-leaf-widget"] = "radio"
    edited["params"]["x-leaf-order"] = ["mode", "row_pitch", "setback", "tags", "label", "boundary", "origin"]
    edited["params"]["x-leaf-sections"] = [
        {"title": "Array Geometry", "params": ["row_pitch", "setback"]},
        {"title": "System Type", "params": ["mode"]},
    ]
    # L4: toggle with pick_param aligns with package_check.interaction_failures.
    edited["params"]["x-leaf-ui"] = {"action": "Pack Tables", "mode": "toggle", "pick_param": "boundary"}

    parent_main_oid = _git(env.bare_a, "rev-parse", f"{env.parent_a.staged_commit}:branch-tools/pack-panels/main.csx")
    parent_lib_oid = _git(env.bare_a, "rev-parse", f"{env.parent_a.staged_commit}:branch-tools/pack-panels/lib/helper.csx")

    resp = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        json={
            "tool_json": edited,
            "expected_parent_commit": env.parent_a.staged_commit,
            "expected_parent_version": "1.0.0",
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["model_invoked"] is False
    assert body["status"] == "staged"
    assert body["version"] == "1.0.1"
    assert body["manifest"]["review"] == {"status": "unreviewed"}
    assert body["change_set_id"] != env.parent_a.change_set_id
    assert body["staged_commit"] != env.parent_a.staged_commit
    # I1: audit trail records ui_save origin and parent linkage.
    with env.store._connection() as conn:
        audit_row = conn.execute(
            "SELECT payload_json FROM customization_audit_events WHERE change_set_id = ? AND next_state = 'staged'",
            (body["change_set_id"],),
        ).fetchone()
    audit_payload = json.loads(audit_row["payload_json"])
    assert audit_payload["origin"] == "ui_save"
    assert audit_payload["parent_change_set_id"] == env.parent_a.change_set_id

    # Every code file in the new commit is byte-identical AND reuses the exact parent Git blob OID.
    child_commit = body["staged_commit"]
    assert _git(env.bare_a, "rev-parse", f"{child_commit}:branch-tools/pack-panels/main.csx") == parent_main_oid
    assert _git(env.bare_a, "rev-parse", f"{child_commit}:branch-tools/pack-panels/lib/helper.csx") == parent_lib_oid
    assert _blob(env.bare_a, f"{child_commit}:branch-tools/pack-panels/main.csx") == env.main_bytes
    assert _blob(env.bare_a, f"{child_commit}:branch-tools/pack-panels/lib/helper.csx") == env.lib_bytes

    # Stage status, manifest, and package endpoints immediately serve the saved version.
    st_resp = env.client.get(f"/api/author/stages/{body['change_set_id']}")
    assert st_resp.status_code == 200
    assert st_resp.json()["status"] == "staged"
    assert st_resp.json()["tool_name"] == "pack-panels"
    assert st_resp.json()["result"]["branch_package"]["version"] == "1.0.1"
    man_resp = env.client.get(f"/api/author/stages/{body['change_set_id']}/manifest")
    assert man_resp.status_code == 200
    assert man_resp.json()["manifest"]["params"]["properties"]["row_pitch"]["x-leaf-widget"] == "slider"
    pkg_resp = env.client.get(f"/api/author/stages/{body['change_set_id']}?view=package")
    assert pkg_resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(pkg_resp.content)) as zf:
        assert zf.read("pack-panels/main.csx") == env.main_bytes
        assert zf.read("pack-panels/lib/helper.csx") == env.lib_bytes

    # UI-only save NEVER signs or publishes directly (no unsigned bypass).
    assert not (env.tools_dir / _UI_SAVE_TENANT_A / "pack-panels" / "1.0.1").exists()

    # Canonical review + signing publishes 1.0.1 with valid ECDSA P-256 tenant-bound envelope.
    rev_resp = env.client.post("/api/author/reviews", json={
        "change_set_id": body["change_set_id"],
        "staged_commit": body["staged_commit"],
        "catalog_digest": body["catalog_digest"],
        "decision": "approve",
    })
    assert rev_resp.status_code == 200, rev_resp.text
    assert rev_resp.json()["status"] == "published"
    pub_dir = env.tools_dir / _UI_SAVE_TENANT_A / "pack-panels" / "1.0.1"
    envelope = json.loads((pub_dir / "envelope.json").read_bytes())
    assert envelope["audience_tenant"] == _UI_SAVE_TENANT_A
    assert envelope["package"]["version"] == "1.0.1"
    sig = bytes.fromhex(envelope.pop("signature"))
    public_key = serialization.load_pem_private_key(env.pem.read_bytes(), password=None).public_key()
    public_key.verify(sig, online_signer.canonical_json(envelope), ec.ECDSA(hashes.SHA256()))
    with zipfile.ZipFile(pub_dir / "package.zip") as zf:
        assert zf.read("pack-panels/main.csx") == env.main_bytes
        assert zf.read("pack-panels/lib/helper.csx") == env.lib_bytes
        assert json.loads(zf.read("pack-panels/tool.json"))["review"] == {"status": "reviewed"}

    # Chained UI edit on the published 1.0.1 produces 1.0.2 and publishes cleanly through the same path.
    edited2 = copy.deepcopy(body["manifest"])
    edited2["params"]["properties"]["row_pitch"]["title"] = "Pitch (ft)"
    resp2 = env.client.post(
        f"/api/author/stages/{body['change_set_id']}/ui-save",
        json={"tool_json": edited2, "expected_parent_commit": body["staged_commit"]},
    )
    assert resp2.status_code == 201, resp2.text
    body2 = resp2.json()
    assert body2["version"] == "1.0.2"
    rev2 = env.client.post("/api/author/reviews", json={
        "change_set_id": body2["change_set_id"],
        "staged_commit": body2["staged_commit"],
        "catalog_digest": body2["catalog_digest"],
        "decision": "approve",
    })
    assert rev2.status_code == 200 and rev2.json()["status"] == "published"

    # Role gates: reviewer/viewer cannot ui-save; editor can ui-save own build but still cannot approve/publish.
    for blocked_role in ("viewer", "reviewer"):
        env.actor["role"] = blocked_role
        denied = env.client.post(
            f"/api/author/stages/{body2['change_set_id']}/ui-save",
            json={"tool_json": body2["manifest"], "expected_parent_commit": body2["staged_commit"]},
        )
        assert denied.status_code == 403
        assert denied.json()["reason_code"] == "tenant_role_denied"
    env.actor["role"] = "editor"
    ed_save = env.client.post(
        f"/api/author/stages/{body2['change_set_id']}/ui-save",
        json={"tool_json": body2["manifest"], "expected_parent_commit": body2["staged_commit"]},
    )
    assert ed_save.status_code == 201
    ed_pub = env.client.post("/api/author/reviews", json={
        "change_set_id": ed_save.json()["change_set_id"],
        "staged_commit": ed_save.json()["staged_commit"],
        "catalog_digest": ed_save.json()["catalog_digest"],
        "decision": "approve",
    })
    assert ed_pub.status_code == 403
    assert ed_pub.json()["reason_code"] == "approver_role_denied"


_DISALLOWED_UI_MUTATIONS = [
    ("add_param", lambda m: m["params"]["properties"].__setitem__("injected", {"type": "string"})),
    ("remove_param", lambda m: m["params"]["properties"].pop("setback")),
    ("rename_param", lambda m: (m["params"]["properties"].__setitem__("spacing", m["params"]["properties"].pop("setback")))),
    ("change_param_type", lambda m: m["params"]["properties"]["row_pitch"].__setitem__("type", "string")),
    ("change_required", lambda m: m["params"].__setitem__("required", ["row_pitch", "setback"])),
    ("change_additional_properties", lambda m: m["params"].__setitem__("additionalProperties", True)),
    ("change_enum_values", lambda m: m["params"]["properties"]["mode"].__setitem__("enum", ["fixed", "tracker", "dual"])),
    ("change_items", lambda m: m["params"]["properties"]["tags"].__setitem__("items", {"type": "integer"})),
    ("change_pattern", lambda m: m["params"]["properties"]["label"].__setitem__("pattern", "^[a-z]+$")),
    ("change_exclusive_minimum", lambda m: m["params"]["properties"]["setback"].__setitem__("exclusiveMinimum", 1)),
    ("change_x_leaf_pick", lambda m: m["params"]["properties"]["boundary"].__setitem__("x-leaf-pick", {"prompt": "Other", "dxf": ["LINE"]})),
    ("change_x_leaf_point", lambda m: m["params"]["properties"]["origin"].__setitem__("x-leaf-point", {"prompt": "Other"})),
    ("change_tool_name", lambda m: m.__setitem__("name", "other-tool")),
    ("change_top_description", lambda m: m.__setitem__("description", "Mutated top description")),
    ("change_entry", lambda m: m.__setitem__("entry", "evil.csx")),
    ("change_capabilities", lambda m: m.__setitem__("capabilities", ["drawing.read", "net.http:https://evil.test"])),
    ("change_hosts", lambda m: m.__setitem__("hosts", {"min_release": 2020, "min_host_api": 1})),
    ("change_timeout_ms", lambda m: m.__setitem__("timeout_ms", 60000)),
    ("change_idempotent", lambda m: m.__setitem__("idempotent", False)),
    ("change_returns", lambda m: m.__setitem__("returns", {"type": "string"})),
    ("change_provenance", lambda m: m.__setitem__("provenance", {**m["provenance"], "author": "human"})),
    ("change_version", lambda m: m.__setitem__("version", "9.9.9")),
    ("change_review", lambda m: m.__setitem__("review", {"status": "reviewed"})),
    ("unknown_top_key_command", lambda m: m.__setitem__("command", "EVIL")),
    ("unknown_top_key_schema_version", lambda m: m.__setitem__("schema_version", 2)),
    ("unknown_param_key", lambda m: m["params"]["properties"]["row_pitch"].__setitem__("x-leaf-visibility", "hidden")),
    ("unknown_ui_key", lambda m: m["params"].__setitem__("x-leaf-ui", {"action": "Run", "mode": "once", "extra": 1})),
    ("unknown_section_key", lambda m: m["params"].__setitem__("x-leaf-sections", [{"title": "A", "params": ["row_pitch"], "collapsed": True}])),
    ("default_wrong_type_str", lambda m: m["params"]["properties"]["row_pitch"].__setitem__("default", "20")),
    ("default_wrong_type_bool", lambda m: m["params"]["properties"]["row_pitch"].__setitem__("default", True)),
    ("default_float_v15", lambda m: m["params"]["properties"]["setback"].__setitem__("default", 5.5)),
    ("default_below_min", lambda m: m["params"]["properties"]["row_pitch"].__setitem__("default", 5)),
    ("default_above_max", lambda m: m["params"]["properties"]["row_pitch"].__setitem__("default", 99)),
    ("default_not_in_enum", lambda m: m["params"]["properties"]["mode"].__setitem__("default", "bogus")),
    ("min_gt_max", lambda m: m["params"]["properties"]["row_pitch"].update({"minimum": 60, "maximum": 50})),
    ("step_zero", lambda m: m["params"]["properties"]["row_pitch"].__setitem__("x-leaf-step", 0)),
    ("step_negative", lambda m: m["params"]["properties"]["row_pitch"].__setitem__("x-leaf-step", -2)),
    ("incompatible_widget", lambda m: m["params"]["properties"]["mode"].__setitem__("x-leaf-widget", "slider")),
    ("enum_names_mismatch", lambda m: m["params"]["properties"]["mode"].__setitem__("x-leaf-enum-names", ["Only One"])),
    ("order_unknown_param", lambda m: m["params"].__setitem__("x-leaf-order", ["row_pitch", "ghost"])),
    ("section_unknown_param", lambda m: m["params"].__setitem__("x-leaf-sections", [{"title": "S", "params": ["ghost"]}])),
    ("host_input_default", lambda m: m["params"]["properties"]["origin"].__setitem__("default", [0, 0])),
]


def test_ui_save_refuses_schema_code_metadata_and_invalid_presentation_mutations(ui_save_env):
    import copy
    from routers import author as author_router

    env = ui_save_env
    before_refs = _git(env.bare_a, "for-each-ref", "--format=%(refname)", "refs/leaf/changes/")
    for label, mutator in _DISALLOWED_UI_MUTATIONS:
        author_router._review_calls.clear()
        candidate = copy.deepcopy(env.manifest)
        mutator(candidate)
        resp = env.client.post(
            f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
            json={"tool_json": candidate, "expected_parent_commit": env.parent_a.staged_commit},
        )
        assert resp.status_code == 422, f"{label}: expected 422, got {resp.status_code}: {resp.text}"
        body = resp.json()
        assert body["reason_code"] == "ui_save_invalid", f"{label}: wrong reason_code {body['reason_code']}"
        assert body.get("failures"), f"{label}: expected explicit field failures"
    assert _git(env.bare_a, "for-each-ref", "--format=%(refname)", "refs/leaf/changes/") == before_refs


def test_ui_save_refuses_code_fields_in_request_envelope(ui_save_env):
    env = ui_save_env
    for bad_key, bad_val in (("main_csx", "evil"), ("files", {"main.csx": "evil"}), ("code", "evil")):
        resp = env.client.post(
            f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
            json={
                "tool_json": env.manifest,
                "expected_parent_commit": env.parent_a.staged_commit,
                bad_key: bad_val,
            },
        )
        assert resp.status_code == 422
        assert resp.json()["reason_code"] == "invalid_ui_save_request"
        assert any(f["path"] == bad_key for f in resp.json()["failures"])


def test_ui_save_refuses_stale_parent_and_supports_idempotent_replay(ui_save_env):
    import copy

    env = ui_save_env
    edited = copy.deepcopy(env.manifest)
    edited["params"]["properties"]["row_pitch"]["title"] = "Updated Pitch"

    # 1. Stale commit SHA -> 409 Conflict.
    bad_commit = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        json={"tool_json": edited, "expected_parent_commit": "0" * 40},
    )
    assert bad_commit.status_code == 409
    assert bad_commit.json()["reason_code"] == "stale_parent"

    # 2. Stale version -> 409 Conflict.
    bad_ver = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        json={
            "tool_json": edited,
            "expected_parent_commit": env.parent_a.staged_commit,
            "expected_parent_version": "0.9.9",
        },
    )
    assert bad_ver.status_code == 409
    assert bad_ver.json()["reason_code"] == "stale_parent"

    # 3. First valid save with idempotency key -> 201; exact replay -> 200 same change_set_id.
    first = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        headers={"Idempotency-Key": "ui-edit-1"},
        json={"tool_json": edited, "expected_parent_commit": env.parent_a.staged_commit},
    )
    assert first.status_code == 201, first.text
    replay = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        headers={"Idempotency-Key": "ui-edit-1"},
        json={"tool_json": edited, "expected_parent_commit": env.parent_a.staged_commit},
    )
    assert replay.status_code == 200
    assert replay.json()["change_set_id"] == first.json()["change_set_id"]
    assert replay.json()["staged_commit"] == first.json()["staged_commit"]

    # 4. Same idempotency key with different payload -> 409 idempotency_replay.
    other = copy.deepcopy(env.manifest)
    other["params"]["properties"]["row_pitch"]["title"] = "Conflicting Pitch"
    mismatch = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        headers={"Idempotency-Key": "ui-edit-1"},
        json={"tool_json": other, "expected_parent_commit": env.parent_a.staged_commit},
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["reason_code"] == "idempotency_replay"

    # 5. Concurrent/second tab saving against already-superseded parent -> 409 stale_parent.
    stale_sibling = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        headers={"Idempotency-Key": "ui-edit-2"},
        json={"tool_json": other, "expected_parent_commit": env.parent_a.staged_commit},
    )
    assert stale_sibling.status_code == 409
    assert stale_sibling.json()["reason_code"] == "stale_parent"

    # 6. Once a newer version (1.0.1) is published, saving against an older parent -> 409 stale_parent.
    pub = env.client.post("/api/author/reviews", json={
        "change_set_id": first.json()["change_set_id"],
        "staged_commit": first.json()["staged_commit"],
        "catalog_digest": first.json()["catalog_digest"],
        "decision": "approve",
    })
    assert pub.status_code == 200 and pub.json()["status"] == "published"
    stale_published = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        headers={"Idempotency-Key": "ui-edit-after-pub"},
        json={"tool_json": other, "expected_parent_commit": env.parent_a.staged_commit},
    )
    assert stale_published.status_code == 409
    assert stale_published.json()["reason_code"] == "stale_parent"


def test_ui_save_enforces_strict_tenant_and_author_isolation_as_404(ui_save_env):
    env = ui_save_env
    before_a = _git(env.bare_a, "for-each-ref", "--format=%(refname)", "refs/leaf/changes/")
    before_b = _git(env.bare_b, "for-each-ref", "--format=%(refname)", "refs/leaf/changes/")

    # Cross-tenant attempt with Tenant A's real stage_id and commit SHA MUST answer 404 (never 403/409).
    env.actor.update({"tenant_id": _UI_SAVE_TENANT_B, "subject": "auth0|owner-b", "role": "owner"})
    cross_tenant = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        json={"tool_json": env.manifest, "expected_parent_commit": env.parent_a.staged_commit},
    )
    assert cross_tenant.status_code == 404
    assert cross_tenant.json()["reason_code"] == "stage_not_available"

    # Another user in the same tenant cannot clone a private draft to escalate source access (404).
    env.actor.update({"tenant_id": _UI_SAVE_TENANT_A, "subject": "auth0|other-editor", "role": "editor"})
    cross_author = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        json={"tool_json": env.manifest, "expected_parent_commit": env.parent_a.staged_commit},
    )
    assert cross_author.status_code == 404
    assert cross_author.json()["reason_code"] == "stage_not_available"

    assert _git(env.bare_a, "for-each-ref", "--format=%(refname)", "refs/leaf/changes/") == before_a
    assert _git(env.bare_b, "for-each-ref", "--format=%(refname)", "refs/leaf/changes/") == before_b


def test_ui_save_dos_bounds_surrogates_and_role_before_parse(ui_save_env):
    import copy
    import time
    from branch_tools import ui_save_validate

    env = ui_save_env
    # M1/N1: 50,000-item uniqueItems default returns 422 quickly (parser node cap + validator cap).
    huge_arr = copy.deepcopy(env.manifest)
    huge_arr["params"]["properties"]["tags"]["default"] = list(range(50_000))
    tv0 = time.monotonic()
    with pytest.raises(ui_save_validate.UiSaveValidationError):
        ui_save_validate.validate_presentation_diff(env.manifest, huge_arr, target="branch")
    assert time.monotonic() - tv0 < 0.5
    t0 = time.monotonic()
    r_arr = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        json={"tool_json": huge_arr, "expected_parent_commit": env.parent_a.staged_commit},
    )
    assert time.monotonic() - t0 < 1.0
    assert r_arr.status_code == 422
    assert r_arr.json()["reason_code"] == "invalid_ui_save_request"

    # Over-cap array under parser node budget still hits validator _MAX_DEFAULT_ARRAY_ITEMS (200).
    mid_arr = copy.deepcopy(env.manifest)
    mid_arr["params"]["properties"]["tags"]["default"] = list(range(500))
    r_mid = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        json={"tool_json": mid_arr, "expected_parent_commit": env.parent_a.staged_commit},
    )
    assert r_mid.status_code == 422
    assert r_mid.json()["reason_code"] == "ui_save_invalid"

    # N1: 200-option array/object enum + 50k-item / 25k-key default + 25k-key junk payload all fail < 0.5s.
    enum_parent = copy.deepcopy(env.manifest)
    enum_parent["params"]["properties"]["arr_enum"] = {
        "type": "array", "enum": [[i, i + 1] for i in range(200)],
    }
    enum_parent["params"]["properties"]["obj_enum"] = {
        "type": "object", "enum": [{"k": i} for i in range(200)],
    }
    arr_bomb = copy.deepcopy(enum_parent)
    arr_bomb["params"]["properties"]["arr_enum"]["default"] = list(range(50_000))
    obj_bomb = copy.deepcopy(enum_parent)
    obj_bomb["params"]["properties"]["obj_enum"]["default"] = {f"k{i}": i for i in range(25_000)}
    junk_manifest = copy.deepcopy(env.manifest)
    junk_manifest.update({f"k{i}": 0 for i in range(25_000)})
    for bad_manifest in (arr_bomb, obj_bomb, junk_manifest):
        tb = time.monotonic()
        with pytest.raises(ui_save_validate.UiSaveValidationError) as exc_info:
            ui_save_validate.validate_presentation_diff(enum_parent, bad_manifest, target="branch")
        assert time.monotonic() - tb < 0.5
        assert len(exc_info.value.failures) <= 50

    t_junk = time.monotonic()
    r_junk = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        json={"tool_json": junk_manifest, "expected_parent_commit": env.parent_a.staged_commit},
    )
    assert time.monotonic() - t_junk < 0.5
    assert r_junk.status_code == 422
    assert r_junk.json()["reason_code"] == "invalid_ui_save_request"

    # M1: catastrophic parent regex + long string default must return 422 quickly (no ReDoS).
    redos = copy.deepcopy(env.manifest)
    redos["params"]["properties"]["label"]["default"] = ("a" * 5000) + "!"
    tv1 = time.monotonic()
    with pytest.raises(ui_save_validate.UiSaveValidationError):
        ui_save_validate.validate_presentation_diff(env.manifest, redos, target="branch")
    assert time.monotonic() - tv1 < 0.5
    t1 = time.monotonic()
    r_re = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        json={"tool_json": redos, "expected_parent_commit": env.parent_a.staged_commit},
    )
    assert time.monotonic() - t1 < 1.5
    assert r_re.status_code == 422
    assert r_re.json()["reason_code"] == "ui_save_invalid"

    # L5: lone UTF-16 surrogate key or value returns 422 (NEVER HTTP 500), and failures cap at 50.
    for raw_payload in (
        b'{"\\ud800":1,"tool_json":{},"expected_parent_commit":"' + b"0" * 40 + b'"}',
        b'{"tool_json":{"x":"\\ud800"},"expected_parent_commit":"' + b"0" * 40 + b'"}',
    ):
        r_sur = env.client.post(
            f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
            content=raw_payload,
            headers={"content-type": "application/json"},
        )
        assert r_sur.status_code == 422, r_sur.text
        assert r_sur.json()["reason_code"] == "invalid_ui_save_request"

    many_keys = {f"bad_{i}": i for i in range(100)}
    many_keys.update({"tool_json": {}, "expected_parent_commit": "0" * 40})
    r_cap = env.client.post(f"/api/author/stages/{env.parent_a.change_set_id}/ui-save", json=many_keys)
    assert r_cap.status_code == 422
    assert len(r_cap.json()["failures"]) <= 50

    # L6: viewer role is denied 403 BEFORE body size check or JSON parsing runs.
    env.actor["role"] = "viewer"
    r_viewer = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        content=b'{"\\ud800":1}',
        headers={"content-type": "application/json", "content-length": "999999"},
    )
    assert r_viewer.status_code == 403
    assert r_viewer.json()["reason_code"] == "tenant_role_denied"


def test_ui_save_hardening_l1_l2_l4_l7_and_concurrent_race(ui_save_env, monkeypatch):
    import copy
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from branch_tools import ui_save_validate

    env = ui_save_env
    # L1: a normal build whose free-text prompt happens to equal the ui-save marker
    # MUST NOT block ui-save or break recover_stage.
    marker = f"ui-save:{env.parent_a.change_set_id}:{env.parent_a.staged_commit}"
    prompt_row, _ = env.store.reserve_stage(
        tenant_id=_UI_SAVE_TENANT_A,
        idempotency_key="author-stage:prompt-collision",
        base_commit=env.base_a,
        desired_platform_release=RELEASE,
        workspace_contract_digest=CONTRACT_DIGEST,
        author_subject="auth0|owner-a",
        request_description=marker,
        request_fingerprint=customization_service._stage_request_fingerprint(marker, "branch", create_name=None),
        tool_target="branch",
    )
    rec_normal = env.client.post(
        "/api/author/stage/recover",
        json={"change_set_id": prompt_row.change_set_id},
    )
    assert rec_normal.status_code == 202
    assert rec_normal.json()["status"] == "admission_pending"

    # L4: non-branch target (archicad) skips Branch-only widget/control checks,
    # and unchanged parent values do not block unrelated presentation edits.
    arch_parent = copy.deepcopy(env.manifest)
    arch_parent["hosts"] = {"archicad_min": 28}
    arch_parent["params"]["properties"] = {
        f"p{i}": {"type": "string", "x-leaf-unit": "legacy"} for i in range(26)
    }
    arch_parent["params"]["required"] = []
    arch_cand = copy.deepcopy(arch_parent)
    arch_cand["params"]["properties"]["p0"]["title"] = "Updated Label"
    merged_arch = ui_save_validate.validate_presentation_diff(arch_parent, arch_cand, target="archicad")
    assert merged_arch["params"]["properties"]["p0"]["title"] == "Updated Label"

    # L7a: uncommitted DB exception deletes the staged Git ref (zero leaked refs).
    before_refs = _git(env.bare_a, "for-each-ref", "--format=%(refname)", "refs/leaf/changes/")
    real_record = env.store.record_ui_save_staged
    monkeypatch.setattr(env.store, "record_ui_save_staged", lambda **_kw: (_ for _ in ()).throw(RuntimeError("pre-commit boom")))
    edited = copy.deepcopy(env.manifest)
    edited["params"]["properties"]["row_pitch"]["title"] = "Saved Pitch"
    r_err = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        headers={"Idempotency-Key": "k-l7-uncommitted"},
        json={"tool_json": edited, "expected_parent_commit": env.parent_a.staged_commit},
    )
    assert r_err.status_code == 503
    assert _git(env.bare_a, "for-each-ref", "--format=%(refname)", "refs/leaf/changes/") == before_refs

    # L7b: post-commit transport error PRESERVES the committed child's Git ref.
    committed_id: list[str] = []

    def _commit_then_drop(**kw):
        row, created = real_record(**kw)
        committed_id.append(row.change_set_id)
        raise RuntimeError("post-commit transport drop")

    monkeypatch.setattr(env.store, "record_ui_save_staged", _commit_then_drop)
    r_drop = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        headers={"Idempotency-Key": "k-l2-replay"},
        json={"tool_json": edited, "expected_parent_commit": env.parent_a.staged_commit},
    )
    assert r_drop.status_code == 503
    assert len(committed_id) == 1
    assert f"refs/leaf/changes/{committed_id[0]}" in _git(
        env.bare_a, "for-each-ref", "--format=%(refname)", "refs/leaf/changes/",
    )
    monkeypatch.setattr(env.store, "record_ui_save_staged", real_record)

    # L1: recover_stage hides genuine ui-save rows while normal rows above remain recoverable.
    rec_ui = env.client.post("/api/author/stage/recover", json={"change_set_id": committed_id[0]})
    assert rec_ui.status_code == 404
    assert rec_ui.json()["status"] == "not_found"

    # L2: replay k-l2-replay succeeds (200), then publish child, then replay AGAIN -> still 200!
    r_rep1 = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        headers={"Idempotency-Key": "k-l2-replay"},
        json={"tool_json": edited, "expected_parent_commit": env.parent_a.staged_commit},
    )
    assert r_rep1.status_code == 200, r_rep1.text
    assert r_rep1.json()["change_set_id"] == committed_id[0]
    pub = env.client.post("/api/author/reviews", json={
        "change_set_id": r_rep1.json()["change_set_id"],
        "staged_commit": r_rep1.json()["staged_commit"],
        "catalog_digest": r_rep1.json()["catalog_digest"],
        "decision": "approve",
    })
    assert pub.status_code == 200 and pub.json()["status"] == "published"
    r_rep_after_pub = env.client.post(
        f"/api/author/stages/{env.parent_a.change_set_id}/ui-save",
        headers={"Idempotency-Key": "k-l2-replay"},
        json={"tool_json": edited, "expected_parent_commit": env.parent_a.staged_commit},
    )
    assert r_rep_after_pub.status_code == 200, r_rep_after_pub.text
    assert r_rep_after_pub.json()["change_set_id"] == committed_id[0]
    assert r_rep_after_pub.json()["status"] == "published"

    # Concurrent double-submit race on a fresh parent: exactly one 201 and one 409 stale_parent.
    fresh = env.stage_branch_build(
        _UI_SAVE_TENANT_A, env.bare_a, env.base_a, "auth0|owner-a",
        _sample_branch_manifest("race-tool", "1.0.0"), env.main_bytes, env.lib_bytes,
    )
    barrier = threading.Barrier(2)

    def _race_submit(idx: int):
        cand = _sample_branch_manifest("race-tool", "1.0.0")
        cand["params"]["properties"]["row_pitch"]["title"] = f"Race {idx}"
        barrier.wait(timeout=5)
        return env.client.post(
            f"/api/author/stages/{fresh.change_set_id}/ui-save",
            headers={"Idempotency-Key": f"race-key-{idx}"},
            json={"tool_json": cand, "expected_parent_commit": fresh.staged_commit},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        res = list(pool.map(_race_submit, (1, 2)))
    assert sorted(r.status_code for r in res) == [201, 409]
    loser = next(r for r in res if r.status_code == 409)
    assert loser.json()["reason_code"] == "stale_parent"
