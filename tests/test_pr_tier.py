"""Explicit PR tier activation, conservative selection, and proof isolation."""

import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
CONTRACT_MANIFEST = ROOT / "scripts/ci/contract-keep.json"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    previous = sys.path[:]
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = previous
    return module


@pytest.fixture
def generator():
    return load_module("pr_tier_generator_test", "scripts/ci/build_pr_tier.py")


@pytest.fixture
def runner():
    return load_module("pr_tier_runner_test", "scripts/run-all-gates.py")


def row(sid, target=None, cwd="server", kind="pytest", **extra):
    return dict(id=sid, cwd=cwd, kind=kind,
                command=["<PYTHON>", "-m", "pytest", target or ("tests/test_" + sid + ".py")], **extra)


def committed_contracts():
    return json.loads(CONTRACT_MANIFEST.read_text(encoding="utf-8"))["suites"]


def inputs():
    proposal = dict(schema="leaf.ci.pr-tier.v1", catchers=["catcher", "removed"],
                    hard_harm_sentinels=[], prerequisites=[], suite_ids=["catcher", "removed"])
    history = {"LEAF-Solar-Design/leaf-web-demo": dict(runs=331, logs=308, fail_files={
        "src/widget.test.js": 2, "test/operatorLoop.test.ts": 1})}
    catalog = dict(schema="leaf.ci.catalog.v1", catalog_sha256="a" * 64, suites=[
        row("catcher"), row("healthy"), row("web-owner", "src/widget.test.jsx", cwd="web"),
        row("harness-owner", "test/operatorLoop.test.ts", cwd="harness", kind="vitest"),
        row("web-version-restore-proof"), row("web-build"), row("harness-tsc-build"),
        row("ci-full-run-manifest-certificates"), row("sentinel"),
        row("unknown", "-c", kind="script"),
    ])
    return proposal, history, ["sentinel"], catalog


def contract_record(sid="catcher", **changes):
    return {"id": sid, "reason": "main-broke", "added": "2026-11-18", "evidence": {"pr": 3332}, **changes}


def manifest_text(*records):
    return json.dumps({"schema": "leaf.ci.contract-keep.v1", "suites": records})


@pytest.fixture
def generation_inputs(generator, tmp_path, monkeypatch):
    path = tmp_path / "contract-keep.json"
    legacy = contract_record("server-w1c-solve-proposal", reason="contract-keep", evidence=None)
    path.write_text(manifest_text(contract_record(), legacy), encoding="utf-8")
    monkeypatch.setattr(generator, "CONTRACT_KEEP_PATH", path)
    documents = inputs()
    documents[3]["suites"].append(row(legacy["id"]))
    return documents


def build(generator, documents):
    return generator.build_document(*documents, {name: "b" * 64 for name in ("proposal", "fail30", "sentinels")})


def test_generator_is_deterministic_and_keeps_failure_owners(generator, generation_inputs):
    documents = generation_inputs
    first = build(generator, documents)
    proposal, history, sentinels, catalog = documents
    catalog["suites"].reverse()
    proposal["suite_ids"].reverse()
    history[generator.REPO_SLUG]["fail_files"] = dict(reversed(list(
        history[generator.REPO_SLUG]["fail_files"].items())))
    second = build(generator, documents)
    assert first == second
    assert first["enabled"] is False
    assert first["suite_ids"] == sorted(first["suite_ids"])
    assert set(first["suite_ids"]) == {
        "catcher", "sentinel", "web-owner", "harness-owner", "unknown",
        "web-version-restore-proof", "web-build", "harness-tsc-build", "ci-full-run-manifest-certificates",
        "server-w1c-solve-proposal"}
    assert first["reasons"]["web-owner"] == ["fail30:web/src/widget.test"]
    assert first["reasons"]["unknown"] == ["unknown-ownership"]
    assert first["generated_from"]["catalog_sha256"] == "a" * 64
    assert set(first["generated_from"]["input_sha256s"]) == {"proposal", "fail30", "sentinels"}


@pytest.mark.parametrize("path", ["widget.test.js", "widget.test.jsx", "web/src/widget.test",
                                  "src/widget.test", "./web/src/widget.test.jsx",
                                  r"web\src\widget.test.js"])
def test_web_path_normalization(runner, path):
    assert runner.pr_tier_path(path) == "web/src/widget.test"
    assert runner.pr_tier_owns(row("web-owner", "src/widget.test.jsx", cwd="web"), path)
    assert not runner.pr_tier_owns(row("server-owner", "tests/widget.test.js"), path)


def test_generator_keeps_cross_cutting_contract_suite_and_proposal_reason(generator, generation_inputs):
    result = build(generator, generation_inputs)
    assert result["reasons"]["catcher"] == ["main-broke", "proposal"]
    assert result["reasons"]["server-w1c-solve-proposal"] == ["contract-keep"]


def assert_contract_memberships(policy, records):
    for record in records:
        sid = record["id"]
        assert sid in policy["suite_ids"], sid
        assert record["reason"] in policy["reasons"][sid], sid


def test_committed_pr_tier_keeps_cross_cutting_contract_suites(generator):
    policy = json.loads((ROOT / "scripts/ci/pr-tier.json").read_text(encoding="utf-8"))
    records = committed_contracts()
    assert generator.CONTRACT_KEEP == tuple(record["id"] for record in records)
    assert_contract_memberships(policy, records)
    by_id = {record["id"]: record for record in records}
    for sid in (
        "scripts-proof-string-sizer", "server-capabilities-project-read", "server-engine-registry-scripts",
        "server-lab-capability-coverage", "server-solar-design-survives-saves",
        "server-solar-tool-solar-string-reports", "server-surface-entitlements", "server-w1-catalog-gates",
        "server-w1-cloud-solve-probe", "server-w1-solve-parity", "server-w1c-solve-proposal",
    ):
        assert by_id[sid] == dict(id=sid, reason="contract-keep", added="2026-11-18", evidence=None)
    sid = "scripts-solar-w1-studio-autofill-solve"
    assert by_id[sid] == dict(id=sid, reason="main-broke", added="2026-11-17", evidence={
        "pr": 3332, "failure": "DISCONTIGUOUS_SOLVE_STRING", "date": "2026-11-17",
        "note": "added by hand on the CI owner's instruction; no second main failure required for this first entry",
    })
    migration = by_id["migration-expand-contract"]
    assert migration["reason"] == "main-broke"
    assert (migration["evidence"]["pr"], migration["evidence"]["job"]) == (3309, 10540)


@pytest.mark.parametrize("sid", ["healthy", "catcher"])
def test_manifest_only_change_fails_membership_invariant(sid):
    policy = dict(suite_ids=["catcher"], reasons={"catcher": ["proposal"]})
    with pytest.raises(AssertionError, match=sid):
        assert_contract_memberships(policy, [dict(id=sid, reason="main-broke")])


def test_generator_retains_unknown_new_and_transitive_prerequisites(generator, generation_inputs):
    documents = generation_inputs
    proposal, _, _, catalog = documents
    proposal["catalog_suite_ids"] = [r["id"] for r in catalog["suites"]] + ["dep-one", "dep-two"]
    catalog["suites"].extend([row("new-suite"), row("dep-one", prerequisites=["dep-two"]), row("dep-two")])
    catalog["suites"][0]["prerequisites"] = ["dep-one"]
    result = build(generator, documents)
    assert {"new-suite", "dep-one", "dep-two", "unknown"} <= set(result["suite_ids"])
    assert result["reasons"]["new-suite"] == ["new-catalog-suite"]
    assert result["reasons"]["dep-two"] == ["prerequisite"]
    assert result["prerequisites"]["dep-one"] == ["dep-two"]


def async_author_row(runner):
    return next(row for row in runner.selection_catalog(ROOT)["suites"]
                if row["id"] == "web-async-author-stage")


@pytest.mark.parametrize("reason", [None, "proposal", "hard-harm-sentinel", "fail30",
                                  "prerequisite", "new-catalog-suite"])
def test_generator_knows_async_browser_owner_and_preserves_other_reasons(generator, runner, reason, generation_inputs):
    documents = generation_inputs
    proposal, history, sentinels, catalog = documents
    owner = async_author_row(runner)
    sid = owner["id"]
    catalog["suites"].append(owner)
    assert runner.pr_tier_owned_paths(owner) == ["web/e2e/async-author-stage.spec.mjs"]
    if reason == "proposal":
        proposal["catchers"].append(sid)
        proposal["suite_ids"].append(sid)
    elif reason == "hard-harm-sentinel":
        sentinels.append(sid)
    elif reason == "fail30":
        history[generator.REPO_SLUG]["fail_files"]["web/e2e/async-author-stage.spec.mjs"] = 1
    elif reason == "prerequisite":
        catalog["suites"][0]["prerequisites"] = [sid]
    elif reason == "new-catalog-suite":
        proposal["catalog_suite_ids"] = [r["id"] for r in catalog["suites"] if r["id"] != sid]
    result = build(generator, documents)
    if reason is None:
        assert sid not in result["suite_ids"]
        assert sid not in result["reasons"]
    else:
        expected = "fail30:web/e2e/async-author-stage.spec.mjs" if reason == "fail30" else reason
        assert result["reasons"][sid] == [expected]
        assert sid in result["suite_ids"]
    assert result["reasons"]["unknown"] == ["unknown-ownership"]
    assert result["reasons"]["web-version-restore-proof"] == ["studio-keep"]
    assert result["reasons"]["sentinel"] == ["hard-harm-sentinel"]


@pytest.mark.parametrize("bad", ["proposal", "fail30", "sentinels", "catalog", "dependency"])
def test_generator_refuses_malformed_inputs(generator, generation_inputs, bad):
    documents = list(generation_inputs)
    if bad == "proposal":
        documents[0]["suite_ids"] = ["catcher", 123]
    elif bad == "fail30":
        documents[1][generator.REPO_SLUG]["fail_files"]["src/widget.test.js"] = "two"
    elif bad == "sentinels":
        documents[2] = {"wrong": "shape"}
    elif bad == "catalog":
        documents[3]["suites"].append(documents[3]["suites"][0])
    else:
        documents[3]["suites"][0]["prerequisites"] = ["missing"]
    with pytest.raises(ValueError):
        build(generator, documents)


@pytest.mark.parametrize("malformed", ["{", '{"suite_ids":[],"suite_ids":[]}', "[]"])
def test_generator_refusal_leaves_existing_output_untouched(generator, generation_inputs, tmp_path, monkeypatch, malformed):
    proposal, history, sentinels, catalog = generation_inputs
    paths = [tmp_path / name for name in ("proposal.json", "fail30.json", "sentinels.json")]
    for path, document in zip(paths, (proposal, history, sentinels)):
        path.write_text(json.dumps(document), encoding="utf-8")
    paths[0].write_text(malformed, encoding="utf-8")
    output = tmp_path / "tier.json"
    output.write_text("previous policy", encoding="utf-8")
    monkeypatch.setattr(generator.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
        a[0], 0, stdout=json.dumps(catalog)))
    assert generator.main(["--proposal", str(paths[0]), "--fail30", str(paths[1]),
                           "--sentinels", str(paths[2]), "--output", str(output)]) == 2
    assert output.read_text(encoding="utf-8") == "previous policy"


@pytest.mark.parametrize("enabled", [False, True])
def test_generator_cli_requires_explicit_activation(generator, generation_inputs, tmp_path, monkeypatch, capsys, enabled):
    proposal, history, sentinels, catalog = generation_inputs
    paths = [tmp_path / name for name in ("proposal.json", "fail30.json", "sentinels.json")]
    for path, document in zip(paths, (proposal, history, sentinels)):
        path.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setattr(generator.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
        a[0], 0, stdout=json.dumps(catalog)))
    argv = ["--proposal", str(paths[0]), "--fail30", str(paths[1]),
            "--sentinels", str(paths[2]), "--stdout"]
    if enabled:
        argv.append("--enabled")
    assert generator.main(argv) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["enabled"] is enabled
    assert document == generator.generate(*paths, catalog=catalog, enabled=enabled)
    document["enabled"] = False
    assert document == generator.generate(*paths, catalog=catalog)


@pytest.mark.parametrize(("contents", "cause"), [
    (None, "contract-keep.json"),
    ("{", "Expecting"),
    ('{"schema":"wrong","suites":[]}', "schema"),
    ('{"schema":"a","schema":"b"}', "duplicate JSON key: schema"),
    (manifest_text(), "suites"),
    (manifest_text({"id": "catcher"}), "added"),
    (manifest_text(contract_record(extra=True)), "extra"),
    (manifest_text(contract_record(), contract_record()), "duplicate suites.id: catcher"),
    (manifest_text(contract_record("catcher/extra")), "catcher/extra"),
    (manifest_text(contract_record(added="2026-02-29")), "catcher added"),
    (manifest_text(contract_record(added="20261118")), "catcher added"),
    (manifest_text(contract_record(reason="keep")), "catcher invalid reason"),
    (manifest_text(contract_record(reason="contract-keep")), "catcher evidence"),
    (manifest_text(contract_record(evidence=None)), "catcher evidence"),
    (manifest_text(contract_record(evidence=[])), "catcher evidence"),
    (manifest_text(contract_record(evidence={})), "catcher evidence"),
    (manifest_text(contract_record(evidence={"date": "2026-13-01"})), "catcher evidence.date"),
    (manifest_text(contract_record("retired")), "live catalog: retired"),
])
def test_invalid_manifest_refuses_generation_and_sync(generator, tmp_path, monkeypatch, capsys, contents, cause):
    proposal, history, sentinels, catalog = inputs()
    paths = [tmp_path / name for name in ("proposal.json", "fail30.json", "sentinels.json")]
    for path, document in zip(paths, (proposal, history, sentinels)):
        path.write_text(json.dumps(document), encoding="utf-8")
    manifest = tmp_path / "contract-keep.json"
    if contents is not None:
        manifest.write_text(contents, encoding="utf-8")
    monkeypatch.setattr(generator, "CONTRACT_KEEP_PATH", manifest)
    monkeypatch.setattr(generator, "live_catalog", lambda: catalog)
    output = tmp_path / "tier.json"
    previous = (ROOT / "scripts/ci/pr-tier.json").read_bytes()
    output.write_bytes(previous)
    for args in (["--proposal", str(paths[0]), "--fail30", str(paths[1]), "--sentinels", str(paths[2])],
                 ["--sync-contract-keep"]):
        assert generator.main([*args, "--output", str(output)]) == 2
        error = capsys.readouterr().err
        assert "contract-keep.json" in error and cause in error
        assert output.read_bytes() == previous


@pytest.fixture
def sync_inputs(generator, tmp_path, monkeypatch):
    manifest = tmp_path / "contract-keep.json"
    manifest.write_text(manifest_text(contract_record("catcher"), contract_record("healthy")), encoding="utf-8")
    monkeypatch.setattr(generator, "CONTRACT_KEEP_PATH", manifest)
    monkeypatch.setattr(generator, "ROOT", tmp_path)  # No proposal, fail30 or sentinels on disk.
    catalog = inputs()[3]
    monkeypatch.setattr(generator, "live_catalog", lambda: catalog)
    tier = dict(schema=generator.SCHEMA, enabled=False,
                catalog_suite_ids=["unknown", "healthy", "catcher"], suite_ids=["unknown", "catcher"],
                reasons={"unknown": ["z", "a"], "catcher": ["proposal"]},
                generated_from={"catalog_sha256": "d" * 64}, prerequisites={"unknown": ["catcher"]},
                extra={"preserved": [3, 2, 1]})
    path = tmp_path / "tier.json"
    path.write_text(json.dumps(tier), encoding="utf-8")
    return path, tier


def test_sync_unions_members_and_reasons_offline(generator, sync_inputs, monkeypatch):
    path, tier = sync_inputs
    argv = ["--sync-contract-keep", "--output", str(path)]
    assert generator.main(argv) == 0
    expected = dict(tier, suite_ids=["catcher", "healthy", "unknown"], reasons={
        "catcher": ["main-broke", "proposal"], "healthy": ["main-broke"], "unknown": ["a", "z"],
    })
    canonical = (json.dumps(expected, indent=2, sort_keys=True) + "\n").encode("utf-8")
    assert path.read_bytes() == canonical
    monkeypatch.setattr(generator.os, "replace", lambda *_: pytest.fail("unchanged file replaced"))
    assert generator.main(argv) == 0
    assert path.read_bytes() == canonical


@pytest.mark.parametrize(("changes", "cause"), [
    ({"catalog_suite_ids": ["catcher", "unknown"]}, "catalog_suite_ids: healthy"),
    ({"schema": "wrong"}, "schema"),
    ({"enabled": 1}, "enabled"),
    ({"suite_ids": "catcher"}, "suite_ids"),
    ({"suite_ids": ["catcher", "catcher"]}, "suite_ids"),
    ({"suite_ids": ["outside"]}, "catalog_suite_ids"),
    ({"catalog_suite_ids": ["catcher", "unknown", "unknown"]}, "catalog_suite_ids"),
    ({"reasons": {"catcher": ["proposal"]}}, "reasons"),
    ({"reasons": {"unknown": [], "catcher": ["proposal"]}}, "unknown"),
    ({"reasons": {"unknown": "x", "catcher": ["proposal"]}}, "unknown"),
    ({"reasons": {"unknown": ["x", "x"], "catcher": ["proposal"]}}, "unknown"),
    ({"reasons": {"unknown": [3], "catcher": ["proposal"]}}, "unknown"),
    ({"prerequisites": {"catcher": ["outside"]}}, "prerequisites"),
])
def test_sync_refusal_preserves_tier(generator, sync_inputs, capsys, changes, cause):
    path, tier = sync_inputs
    previous = json.dumps(dict(tier, **changes)).encode("utf-8")
    path.write_bytes(previous)
    assert generator.main(["--sync-contract-keep", "--output", str(path)]) == 2
    assert cause in capsys.readouterr().err
    assert path.read_bytes() == previous


def test_sync_committed_tier_is_byte_identical(generator, tmp_path):
    committed = (ROOT / "scripts/ci/pr-tier.json").read_bytes()
    path = tmp_path / "tier.json"
    path.write_bytes(committed)
    assert generator.main(["--sync-contract-keep", "--output", str(path)]) == 0
    assert path.read_bytes() == committed


def stub_suites(runner):
    return [runner.Suite(sid, sid, "pytest", runner.REPO / "server",
                         [sys.executable, "-m", "pytest", "tests/test_" + sid + ".py"], 1)
            for sid in ("tier-member", "changed", "healthy", "new-suite", "web-build",
                        "harness-tsc-build", "ci-full-run-manifest-certificates", "dependency", "priority")]


def policy_for(suites, enabled=True):
    return dict(schema="leaf.ci.pr-tier.v1", enabled=enabled, suite_ids=["tier-member"],
                catalog_suite_ids=[s.id for s in suites if s.id != "new-suite"],
                prerequisites={"changed": ["dependency"]})


@pytest.mark.parametrize("event", ["PULL_REQUEST_CREATED", "PULL_REQUEST_UPDATED", "PULL_REQUEST_REOPENED",
                                   "PUSH", "PULL_REQUEST_MERGED", ""])
@pytest.mark.parametrize("policy", ["enabled", "disabled", "missing", "malformed", "schema", "flag", "ids"])
def test_active_check_shares_runner_validation(generator, runner, tmp_path, monkeypatch, capsys, event, policy):
    monkeypatch.delenv("LEAF_CI_FULL", raising=False)
    path = tmp_path / "policy.json"
    document = policy_for(stub_suites(runner), enabled=policy != "disabled")
    if policy == "schema":
        document["schema"] = "other"
    elif policy == "flag":
        document["enabled"] = "true"
    elif policy == "ids":
        document["suite_ids"] = ["absent-from-recorded-catalog"]
    if policy != "missing":
        path.write_text("{" if policy == "malformed" else json.dumps(document), encoding="utf-8")
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", event)
    monkeypatch.setattr(generator, "generate", lambda *a, **kw: pytest.fail("active check generated a policy"))
    usable = runner.load_pr_tier(path, quiet=True) is not None
    assert usable == (policy == "enabled")
    assert generator.main(["--active", str(path)]) == 0
    captured = capsys.readouterr()
    assert captured.out == ("1\n" if usable and event in {
        "PULL_REQUEST_CREATED", "PULL_REQUEST_UPDATED", "PULL_REQUEST_REOPENED"} else "0\n")
    assert captured.err == ""


@pytest.mark.parametrize("event", ["PULL_REQUEST_CREATED", "PULL_REQUEST_UPDATED", "PULL_REQUEST_REOPENED"])
@pytest.mark.parametrize("full", [None, "1", "0", "true", ""])
def test_active_check_honors_only_explicit_full(generator, runner, tmp_path, monkeypatch, capsys, event, full):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(policy_for(stub_suites(runner))), encoding="utf-8")
    monkeypatch.delenv("LEAF_CI_FULL", raising=False)
    if full is not None:
        monkeypatch.setenv("LEAF_CI_FULL", full)
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", event)
    if full == "1":
        monkeypatch.setattr(generator, "load_runner", lambda: pytest.fail("full run checked tier policy"))
    assert generator.main(["--active", str(path)]) == 0
    captured = capsys.readouterr()
    assert captured.out == ("0\n" if full == "1" else "1\n")
    assert captured.err == ""


@pytest.fixture
def main_history(runner, monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                              text=True).stdout.strip()

    git("init")
    git("config", "user.name", "Tier fixture")
    git("config", "user.email", "tier@example.test")
    (repo / "baseline.txt").write_text("baseline\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "judged baseline")
    base = git("rev-parse", "HEAD")
    target = repo / "server/tests/test_changed.py"
    target.parent.mkdir(parents=True)
    target.write_text("# changed\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "main change")
    head = git("rev-parse", "HEAD")
    git("checkout", "--detach", base)
    (repo / "sibling.txt").write_text("sibling\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "unjudged sibling")
    sibling = git("rev-parse", "HEAD")
    blob = git("rev-parse", "HEAD:sibling.txt")
    git("checkout", "--detach", head)
    monkeypatch.setattr(runner, "REPO", repo)
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", "PUSH")
    monkeypatch.setenv("CODEBUILD_WEBHOOK_HEAD_REF", "refs/heads/main")
    monkeypatch.setenv("CODEBUILD_RESOLVED_SOURCE_VERSION", head)
    monkeypatch.setenv("HEAD_SHA", head)
    monkeypatch.setenv("TRUSTED_SHA", head)
    monkeypatch.setenv("LEAF_CI_LAST_JUDGED_SHA", base)
    monkeypatch.delenv("LEAF_CI_FULL", raising=False)
    monkeypatch.delenv("LEAF_CHANGED_PATHS", raising=False)
    return dict(base=base, head=head, sibling=sibling, blob=blob)


@pytest.mark.parametrize("baseline", ["valid", "missing", "malformed", "unavailable",
                                      "notancestor", "self", "blob"])
def test_main_activation_and_changed_paths_share_judged_baseline(
        generator, runner, main_history, monkeypatch, tmp_path, capsys, baseline):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(policy_for(stub_suites(runner))), encoding="utf-8")
    monkeypatch.setattr(generator, "load_runner", lambda: runner)
    values = dict(valid=main_history["base"], malformed="main", unavailable="f" * 40,
                  notancestor=main_history["sibling"], self=main_history["head"],
                  blob=main_history["blob"])
    if baseline == "missing":
        monkeypatch.delenv("LEAF_CI_LAST_JUDGED_SHA")
    else:
        monkeypatch.setenv("LEAF_CI_LAST_JUDGED_SHA", values[baseline])
    assert generator.main(["--active", str(path)]) == 0
    assert capsys.readouterr().out == ("1\n" if baseline == "valid" else "0\n")
    if baseline == "valid":
        # Main's trusted policy SHA normally equals HEAD. It is not the diff base.
        assert runner.pr_tier_base() == main_history["base"]
        monkeypatch.setenv("LEAF_CHANGED_PATHS", '["unrelated.txt"]')
        assert runner.pr_tier_changed_paths() == ["server/tests/test_changed.py"]
        rc, ran, data = invoke(runner, monkeypatch, tmp_path, policy_for(stub_suites(runner)))
        assert rc == 0
        assert "changed" in ran and "healthy" not in ran
        assert data["mode"] == data["execution_mode"] == data["selection_mode"] == "tier"
    else:
        with pytest.raises(ValueError):
            runner.pr_tier_changed_paths()
        suites = stub_suites(runner)
        assert runner.select_pr_tier(suites, policy_for(suites)) == suites


@pytest.mark.parametrize("bad_head", ["", "main", "a" * 40])
def test_main_requires_exact_resolved_head(
        generator, runner, main_history, monkeypatch, tmp_path, capsys, bad_head):
    monkeypatch.setenv("CODEBUILD_RESOLVED_SOURCE_VERSION", bad_head)
    monkeypatch.setattr(generator, "load_runner", lambda: runner)
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(policy_for(stub_suites(runner))), encoding="utf-8")
    assert generator.main(["--active", str(path)]) == 0
    assert capsys.readouterr().out == "0\n"
    with pytest.raises(ValueError):
        runner.pr_tier_changed_paths()


def test_main_full_promotion_skips_tier(generator, main_history, monkeypatch, capsys):
    monkeypatch.setenv("LEAF_CI_FULL", "1")
    monkeypatch.setattr(generator, "load_runner", lambda: pytest.fail("full run checked tier"))
    assert generator.main(["--active", "unused-policy.json"]) == 0
    assert capsys.readouterr().out == "0\n"


@pytest.mark.parametrize("failure", [OSError("git unavailable"), subprocess.TimeoutExpired("git", 30)])
def test_main_git_failure_disables_activation_and_runs_all_suites(
        generator, runner, main_history, monkeypatch, tmp_path, capsys, failure):
    def unavailable(*args, **kwargs):
        raise failure

    monkeypatch.setattr(generator, "load_runner", lambda: runner)
    monkeypatch.setattr(runner.subprocess, "run", unavailable)
    assert generator.main(["--active", str(tmp_path / "policy.json")]) == 0
    assert capsys.readouterr().out == "0\n"
    suites = stub_suites(runner)
    assert runner.select_pr_tier(suites, policy_for(suites)) == suites


def invoke(runner, monkeypatch, tmp_path, policy=None, flags=(), jobs=1, suites=None, observed=None):
    suites = stub_suites(runner) if suites is None else suites
    monkeypatch.setattr(runner, "build_suites", lambda: suites)
    monkeypatch.setattr(runner, "migrate_gate_database", lambda suites: None)
    monkeypatch.setattr(runner.time, "perf_counter", lambda: 1.0)
    ran = []

    def fake_run(suite, log_dir, attempt):
        ran.append(suite.id)
        if observed is not None:
            observed.append(suite)
        return runner.Result(suite, "PASS", "1", 0.1, counts={"got": 1, "passed": 1})

    monkeypatch.setattr(runner, "run_suite_guarded", fake_run)
    result_path = tmp_path / "result.json"
    argv = ["run-all-gates.py", "--jobs", str(jobs), "--retry", "0", "--log-dir", str(tmp_path),
            "--result-json", str(result_path), *flags]
    if policy is not None:
        tier_path = ROOT / "scripts/ci/pr-tier.json" if policy == "committed" else tmp_path / "tier-policy.json"
        if policy not in ("missing", "committed"):
            tier_path.write_text(json.dumps(policy) if isinstance(policy, dict) else policy, encoding="utf-8")
        argv.extend(["--tier-file", str(tier_path)])
    monkeypatch.setattr(sys, "argv", argv)
    rc = runner.main()
    return rc, ran, json.loads(result_path.read_text()) if result_path.exists() else None


@pytest.mark.parametrize("policy", ["disabled", "missing", "{", "[]", "bad-flag", "bad-ids"])
@pytest.mark.parametrize("flags", [(), ("--only", "healthy"), ("--shard-count", "2", "--shard-index", "0")])
def test_unavailable_or_disabled_tier_matches_existing_run(runner, monkeypatch, tmp_path, capsys, policy, flags):
    monkeypatch.setenv("LEAF_CHANGED_PATHS", "not-json-must-not-be-read")
    before_rc, before_ids, before_data = invoke(runner, monkeypatch, tmp_path, flags=flags)
    before_output = capsys.readouterr().out
    document = policy
    if policy in ("disabled", "bad-flag", "bad-ids"):
        document = policy_for(stub_suites(runner), enabled=False if policy == "disabled" else True)
        if policy == "bad-flag":
            document["enabled"] = "true"
        if policy == "bad-ids":
            document["suite_ids"] = "tier-member"
    after_rc, after_ids, after_data = invoke(runner, monkeypatch, tmp_path, document, flags=flags)
    after_output = capsys.readouterr().out
    info = [line for line in after_output.splitlines(keepends=True) if line.startswith("INFO:")]
    assert len(info) == 1
    assert after_output.replace(info[0], "", 1) == before_output
    assert after_rc == before_rc == 0
    assert after_ids == before_ids
    assert after_data == before_data


@pytest.mark.parametrize("jobs", [1, 2])
def test_enabled_tier_adds_changed_new_priority_and_prerequisites(
        runner, monkeypatch, tmp_path, capsys, jobs):
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["server/tests/test_changed.py"]')
    monkeypatch.setenv("LEAF_PRIORITY_SUITES", '["priority"]')
    document = policy_for(stub_suites(runner))
    rc, ran, data = invoke(runner, monkeypatch, tmp_path, document, jobs=jobs)
    assert rc == 0
    assert set(ran) == {"tier-member", "changed", "new-suite", "priority", "dependency",
                        "web-build", "harness-tsc-build", "ci-full-run-manifest-certificates"}
    assert data["mode"] == data["execution_mode"] == data["selection_mode"] == "tier"
    assert data["selection"].startswith("mode=tier ")
    assert all(entry["mode"] == "tier" for entry in data["results"])
    attempts = [json.loads(line) for path in (tmp_path / "attempts").glob("*.jsonl")
                for line in path.read_text().splitlines()]
    assert attempts and all(row["mode"] == "tier" for row in attempts)
    output = capsys.readouterr().out
    assert "mode=tier" in output
    assert "omitting catalog suites outside tier and changed tests: healthy" in output
    assert "PROVEN:" not in output


def test_unknown_changed_paths_conservatively_runs_everything_in_tier_mode(runner, monkeypatch, tmp_path):
    monkeypatch.setenv("LEAF_CHANGED_PATHS", "not-json")
    rc, ran, data = invoke(runner, monkeypatch, tmp_path, policy_for(stub_suites(runner)))
    assert rc == 0
    assert set(ran) == {s.id for s in stub_suites(runner)}
    assert data["mode"] == "tier"


@pytest.fixture
def async_author_case(runner, monkeypatch):
    owner = async_author_row(runner)
    suite = runner.Suite(owner["id"], owner["label"], owner["kind"], ROOT / owner["cwd"],
                         owner["command"], None)
    unknown = runner.Suite("unknown", "unknown npm script", "script", runner.WEB,
                           ["npm", "run", "unknown"], None)
    suites = [suite, unknown]
    document = dict(suite_ids=[unknown.id], catalog_suite_ids=[s.id for s in suites],
                    reasons={unknown.id: ["unknown-ownership"]})
    monkeypatch.delenv("LEAF_PRIORITY_SUITES", raising=False)
    return suites, document


@pytest.mark.parametrize("changed", [["server/site.py"], ["platform/auth.py"],
                                    ["docs/ci.md"], ["README.md"],
                                    ["server/site.py", "docs/ci.md", "CHANGELOG.md"]])
def test_scoped_non_web_changes_omit_only_async_unknown_inclusion(
        runner, monkeypatch, async_author_case, changed):
    suites, document = async_author_case
    monkeypatch.setenv("LEAF_CHANGED_PATHS", json.dumps(changed))
    assert runner.select_pr_tier(suites, document) == suites[1:]


@pytest.mark.parametrize("changed", [
    ["web/src/app.js"], ["web/README.md"], ["web/package.json"],
    ["web/e2e/async-author-stage.spec.mjs"], ["scripts/ci.md"], ["dispatch/worker.py"],
    [".github/workflows/ci.yml"], [".codebuild/ci.sh"], ["package.json"],
    ["package-lock.json"], ["pyproject.toml"], ["tsconfig.json"], ["main.py"],
    ["tests/test_gate.py"], ["unknown/path.md"], ["server/site.py", "web/src/app.js"],
    ["server/../web/src/app.js"], ["/server/site.py"], ["./server/site.py"],
    ["server//site.py"], ["server/"], [r"server\site.py"], ["server/.config"],
    [], [None], [123], "not-json", None,
])
def test_async_proof_keeps_web_ci_config_and_uncertain_changes(
        runner, monkeypatch, async_author_case, changed):
    suites, document = async_author_case
    if changed is None:
        def unavailable():
            raise ValueError("PR changed paths unavailable")
        monkeypatch.setattr(runner, "pr_tier_changed_paths", unavailable)
    else:
        monkeypatch.setenv("LEAF_CHANGED_PATHS", changed if isinstance(changed, str) else json.dumps(changed))
    assert runner.select_pr_tier(suites, document) == suites


@pytest.mark.parametrize("reason", [None, "proposal", "hard-harm-sentinel", "fail30:web/e2e/async-author-stage.spec.mjs"])
def test_async_tier_membership_is_never_removed_by_non_web_scope(
        runner, monkeypatch, async_author_case, reason):
    suites, document = async_author_case
    document["suite_ids"].append(suites[0].id)
    if reason is not None:
        document["reasons"][suites[0].id] = [reason]
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["docs/ci.md"]')
    assert runner.select_pr_tier(suites, document) == suites


def test_full_mode_keeps_async_proof(runner, monkeypatch, tmp_path, async_author_case):
    suites, _ = async_author_case
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["docs/ci.md"]')
    monkeypatch.setattr(runner, "select_pr_tier", lambda *a: pytest.fail("full mode used tier selection"))
    rc, ran, data = invoke(runner, monkeypatch, tmp_path, suites=suites)
    assert rc == 0 and ran == [s.id for s in suites]
    assert "mode" not in data


DEFERRED_SUITES = {
    "web-studio-panels-proof", "web-studio-panels-proof-2", "web-version-restore-proof",
    "web-version-restore-proof-2", "web-author-quota-gate", "studio-walk-regressions",
    "harness-vitest", "server-lab-runs",
    "scripts-solar-w1-studio-autofill-solve", "web-link-service-flow",
}


@pytest.fixture
def deferred_case(runner, monkeypatch):
    suites = runner.build_suites()
    document = json.loads((ROOT / "scripts/ci/pr-tier.json").read_text(encoding="utf-8"))
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", "PULL_REQUEST_UPDATED")
    monkeypatch.delenv("TRUSTED_SHA", raising=False)
    monkeypatch.delenv("LEAF_PRIORITY_SUITES", raising=False)
    return suites, document


@pytest.mark.parametrize("event", [
    "PULL_REQUEST_CREATED", "PULL_REQUEST_UPDATED", "PULL_REQUEST_REOPENED",
])
def test_unrelated_pr_defers_every_pr_scoped_suite(runner, monkeypatch, deferred_case, event):
    # Read-record deferral has its own tests below; this pins the scope table.
    suites, document = deferred_case
    monkeypatch.setenv("LEAF_PR_FAMILY_FILTER", "0")
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["docs/ci.md", "tools/xbench/README.md"]')
    monkeypatch.delenv("CODEBUILD_WEBHOOK_EVENT")
    baseline = runner.select_pr_tier(suites, document)
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", event)
    selected = runner.select_pr_tier(suites, document)
    scoped = DEFERRED_SUITES | set(document["pr_scopes"])
    assert DEFERRED_SUITES <= {s.id for s in baseline}
    assert not scoped & {s.id for s in selected}
    assert selected == [s for s in baseline if s.id not in scoped]
    # web-build is PR-scoped; the other unconditional prerequisites still run.
    assert set(runner.PR_TIER_PREREQUISITES) - {"web-build"} <= {s.id for s in selected}


@pytest.mark.parametrize("sid,path", [
    ("web-studio-panels-proof", "web/e2e/campaign-panel.spec.mjs"),
    ("web-studio-panels-proof", "web/src/campaigns/CampaignPanel.jsx"),
    ("web-studio-panels-proof", "web/next.config.js"),
    ("web-studio-panels-proof-2", "web/e2e/project-page-editor.spec.mjs"),
    ("web-studio-panels-proof-2", "web/next.config.js"),
    ("web-version-restore-proof", "web/e2e/local/version-restore.spec.mjs"),
    ("web-version-restore-proof", "web/fixtures/version.json"),
    ("web-version-restore-proof", "contract/version_restore.json"),
    ("web-version-restore-proof-2", "web/e2e/local/version-restore-2.spec.mjs"),
    ("web-version-restore-proof-2", "web/fixtures/version.json"),
    ("web-version-restore-proof-2", "contract/version_restore.json"),
    ("web-author-quota-gate", "web/e2e/author-quota-gate.spec.mjs"),
    ("web-author-quota-gate", "contract/author_quota.json"),
    ("studio-walk-regressions", "web/e2e/regressions/runGate.mjs"),
    ("studio-walk-regressions", "dispatch/worker.py"),
    ("harness-vitest", "harness/test/operatorLoop.test.ts"),
    ("harness-vitest", "platform/migrations/0084_lab_runs.sql"),
    ("server-lab-runs", "server/tests/test_lab_runs.py"),
    ("server-lab-runs", "platform/migrations/0084_lab_runs.sql"),
    # The #3332 main break that earned autofill-solve its main-broke membership.
    ("scripts-solar-w1-studio-autofill-solve", "server/solar_project_solve.py"),
    ("scripts-solar-w1-studio-autofill-solve", "data/rooftop_demo.v2.intake.json"),
    ("scripts-solar-w1-studio-autofill-solve",
     "docs/parity/evidence/auto-fill-then-solve/rooftop-demo/studio-responses.json"),
    ("scripts-solar-w1-studio-autofill-solve", "scripts/solar_w1_studio_solve.py"),
    ("web-link-service-flow", "web/e2e/local/link-service-flow.spec.mjs"),
    ("web-link-service-flow", "harness/src/server.ts"),
    ("web-link-service-flow", "server/site.py"),
])
def test_related_pr_keeps_deferred_suite(runner, monkeypatch, deferred_case, sid, path):
    suites, document = deferred_case
    monkeypatch.setenv("LEAF_CHANGED_PATHS", json.dumps(["docs/ci.md", path]))
    selected = runner.select_pr_tier(suites, document)
    assert sid in {s.id for s in selected}
    original = next(s for s in suites if s.id == sid)
    assert next(s for s in selected if s.id == sid) is original


@pytest.mark.parametrize("changed", [
    ["web/src/App.jsx"], ["harness/src/server.ts"], ["docs/ci.md", "web/src/api.js"],
])
def test_web_or_harness_pr_defers_python_autofill_chain(runner, monkeypatch, deferred_case, changed):
    # The autofill chain reads scripts/, server/, data/ and docs/parity only.
    suites, document = deferred_case
    monkeypatch.setenv("LEAF_CHANGED_PATHS", json.dumps(changed))
    assert "scripts-solar-w1-studio-autofill-solve" not in {s.id for s in runner.select_pr_tier(suites, document)}


def test_mixed_pr_paths_retain_only_affected_deferred_suites(runner, monkeypatch, deferred_case):
    suites, document = deferred_case
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["docs/ci.md", "platform/migrations/0084_lab_runs.sql"]')
    selected = {s.id for s in runner.select_pr_tier(suites, document)}
    assert selected & DEFERRED_SUITES == DEFERRED_SUITES - {
        "web-studio-panels-proof", "web-studio-panels-proof-2", "web-version-restore-proof",
        "web-version-restore-proof-2", "web-author-quota-gate",
    }


@pytest.mark.parametrize("changed", [
    [], None, "not-json", [None], [123], [""],
    ["scripts/ci/build_pr_tier.py"], [".codebuild/ci.sh"], [".github/workflows/ci.yml"],
    ["README.md"], ["unknown/file.py"], ["docs/.config/file"],
    ["docs/../ci.md"], ["docs/./ci.md"], ["docs//ci.md"], ["docs/"],
    ["/docs/ci.md"], [r"docs\ci.md"], ["docs/C:ci.md"],
    ["docs/ci.md\n"], ["docs/ci\x00.md"], ["docs/ci\x7f.md"],
    ["docs/ ci.md"], ["docs/ci file.md"], ["docs/ci.md", "scripts/shared.py"],
])
def test_uncertain_or_shared_pr_keeps_all_deferred_suites(
        runner, monkeypatch, deferred_case, changed):
    suites, document = deferred_case
    if changed is None:
        def unavailable():
            raise ValueError("PR changed paths unavailable")
        monkeypatch.setattr(runner, "pr_tier_changed_paths", unavailable)
    else:
        monkeypatch.setenv("LEAF_CHANGED_PATHS", changed if isinstance(changed, str) else json.dumps(changed))
    assert DEFERRED_SUITES <= {s.id for s in runner.select_pr_tier(suites, document)}


def test_mixed_pr_paths_keep_only_related_deferred_suites(runner, monkeypatch, deferred_case):
    suites, document = deferred_case
    monkeypatch.setenv("LEAF_CHANGED_PATHS", json.dumps([
        "docs/ci.md", "platform/migrations/0084_lab_runs.sql", "tools/xbench/README.md",
    ]))
    selected = {s.id for s in runner.select_pr_tier(suites, document)}
    assert selected & DEFERRED_SUITES == DEFERRED_SUITES - {
        "web-studio-panels-proof", "web-studio-panels-proof-2", "web-version-restore-proof",
        "web-version-restore-proof-2", "web-author-quota-gate",
    }


@pytest.mark.parametrize("event", ["PULL_REQUEST_MERGED", "PULL_REQUEST_CLOSED", "BUILD", ""])
def test_other_contexts_preserve_existing_family_selection(runner, monkeypatch, deferred_case, event):
    suites, document = deferred_case
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["docs/adn-purchase-walkthrough.md"]')
    monkeypatch.delenv("CODEBUILD_WEBHOOK_EVENT")
    baseline = runner.select_pr_tier(suites, document)
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", event)
    assert runner.select_pr_tier(suites, document) == baseline


def test_main_push_keeps_five_even_on_safe_web_family_path(runner, monkeypatch, deferred_case):
    suites, document = deferred_case
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", "PUSH")
    monkeypatch.setenv("CODEBUILD_WEBHOOK_HEAD_REF", "refs/heads/main")
    monkeypatch.setattr(runner, "pr_tier_changed_paths", lambda: ["docs/adn-purchase-walkthrough.md"])
    assert DEFERRED_SUITES <= {s.id for s in runner.select_pr_tier(suites, document)}


@pytest.mark.parametrize("sid", sorted(DEFERRED_SUITES))
def test_pr_priority_keeps_deferred_suite_on_safe_web_family_path(
        runner, monkeypatch, deferred_case, sid):
    suites, document = deferred_case
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["docs/adn-purchase-walkthrough.md"]')
    monkeypatch.setenv("LEAF_PRIORITY_SUITES", json.dumps([sid]))
    assert {s.id for s in runner.select_pr_tier(suites, document)} & DEFERRED_SUITES == {sid}


def test_pr_dependency_readds_deferred_suite_before_family_pruning(runner, monkeypatch, deferred_case):
    suites, document = deferred_case
    document["prerequisites"] = {"harness-tsc-build": ["web-version-restore-proof"],
                                 "web-version-restore-proof": ["web-studio-panels-proof"]}
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["docs/adn-purchase-walkthrough.md"]')
    selected = {s.id for s in runner.select_pr_tier(suites, document)}
    assert {"harness-tsc-build", "web-version-restore-proof", "web-studio-panels-proof"} <= selected


def test_new_deferred_suite_is_preserved_on_pr(runner, monkeypatch, deferred_case):
    suites, document = deferred_case
    document["catalog_suite_ids"].remove("web-studio-panels-proof")
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["docs/adn-purchase-walkthrough.md"]')
    assert "web-studio-panels-proof" in {s.id for s in runner.select_pr_tier(suites, document)}


# Tier members whose only reasons are proposal/fail30/unknown-ownership and whose
# traced read record (.codebuild/suite-reads.json) names no web/ or harness/ path.
READ_DEFERRED_ON_FRONTEND = {
    "server-sip-r3a-graph", "server-sip-r5-routes", "server-solar-frames-piles",
    "server-demo-actor", "executor",
}
# Never deferred: hard-harm sentinels, contract keeps, main breaks, prerequisites.
READ_NEVER_DEFERRED = {
    "server-entity-scope-binding", "server-operator-router-authz-negative",
    "server-w1-solve-parity", "server-contract-freeze", "ci-full-run-manifest-certificates",
}


def _ids(runner, suites, document):
    return {s.id for s in runner.select_pr_tier(suites, document)}


def _without_pr_scopes(document):
    copy = dict(document)
    copy.pop("pr_scopes", None)
    return copy


@pytest.mark.parametrize("changed", [
    ["web/src/components/converse/PlanCard.jsx"],
    ["harness/src/agent/converseLoop.ts"],
    ["web/src/App.jsx", "harness/test/conversePlanMode.test.ts"],
])
def test_frontend_pr_defers_backend_suites_by_read_record(runner, monkeypatch, deferred_case, changed):
    suites, document = deferred_case
    document = _without_pr_scopes(document)
    monkeypatch.setenv("LEAF_CHANGED_PATHS", json.dumps(changed))
    monkeypatch.setenv("LEAF_PR_FAMILY_FILTER", "0")
    before = _ids(runner, suites, document)
    monkeypatch.delenv("LEAF_PR_FAMILY_FILTER")
    after = _ids(runner, suites, document)
    assert READ_DEFERRED_ON_FRONTEND <= before - after
    assert READ_NEVER_DEFERRED <= after
    assert set(runner.PR_TIER_PREREQUISITES) <= after
    skipped = before - after
    # Every skip is an eligible tier member whose record misses each changed root.
    records, _ = runner.load_pr_tier_suite_reads()
    roots = {p.split("/", 1)[0] for p in changed}
    assert skipped <= runner.pr_tier_read_deferrable(document, {s.id for s in suites}, records)
    assert all(not records[sid] & roots for sid in skipped)
    assert len(skipped) >= 15


@pytest.mark.parametrize("changed", [
    ["server/turn_runner.py"],
    ["web/src/App.jsx", "server/routers/sessions.py"],
    ["da/store.py"],
])
def test_backend_pr_keeps_suites_whose_record_reads_it(runner, monkeypatch, deferred_case, changed):
    suites, document = deferred_case
    document = _without_pr_scopes(document)
    monkeypatch.setenv("LEAF_CHANGED_PATHS", json.dumps(changed))
    after = _ids(runner, suites, document)
    records, _ = runner.load_pr_tier_suite_reads()
    roots = {p.split("/", 1)[0] for p in changed}
    for sid in READ_DEFERRED_ON_FRONTEND:
        if records[sid] & roots:
            assert sid in after


@pytest.mark.parametrize("changed", [
    ["server/requirements.txt"], ["platform/requirements.txt"],
    ["web/src/App.jsx", "scripts/run-all-gates.py"], [".codebuild/suite-reads.json"],
    ["web/src/App.jsx", "README.md"], ["web/src/../x.js"], [],
])
def test_run_all_shared_or_unscoped_paths_keep_every_read_deferrable_suite(
        runner, monkeypatch, deferred_case, changed):
    suites, document = deferred_case
    document = _without_pr_scopes(document)
    monkeypatch.setenv("LEAF_CHANGED_PATHS", json.dumps(changed))
    assert READ_DEFERRED_ON_FRONTEND <= _ids(runner, suites, document)


def test_read_deferral_off_switch_main_push_and_unreadable_records_keep_tier(
        runner, monkeypatch, deferred_case):
    suites, document = deferred_case
    document = _without_pr_scopes(document)
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["web/src/App.jsx"]')
    monkeypatch.setenv("LEAF_PR_FAMILY_FILTER", "0")
    assert READ_DEFERRED_ON_FRONTEND <= _ids(runner, suites, document)
    monkeypatch.delenv("LEAF_PR_FAMILY_FILTER")

    def unreadable():
        raise ValueError("invalid suite read record")
    original = runner.load_pr_tier_suite_reads
    monkeypatch.setattr(runner, "load_pr_tier_suite_reads", unreadable)
    assert READ_DEFERRED_ON_FRONTEND <= _ids(runner, suites, document)
    monkeypatch.setattr(runner, "load_pr_tier_suite_reads", original)
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", "PUSH")
    monkeypatch.setenv("CODEBUILD_WEBHOOK_HEAD_REF", "refs/heads/main")
    monkeypatch.delenv("TRUSTED_SHA", raising=False)
    monkeypatch.setattr(runner, "pr_tier_changed_paths", lambda: ["web/src/App.jsx"])
    assert READ_DEFERRED_ON_FRONTEND <= _ids(runner, suites, document)


def test_read_deferral_keeps_owned_priority_dependency_and_wildcard_suites(
        runner, monkeypatch, deferred_case):
    suites, document = deferred_case
    document = _without_pr_scopes(document)
    records, run_all = runner.load_pr_tier_suite_reads()
    sid = "server-sip-r3a-graph"
    test_file = next(p for p in runner.pr_tier_owned_paths(next(
        r for r in runner.web_family_rows(suites) if r["id"] == sid)) if p.endswith(".py"))
    # A stale record that omits the suite's own test root cannot skip it.
    stale = dict(records, **{sid: frozenset({"da"})})
    monkeypatch.setattr(runner, "load_pr_tier_suite_reads", lambda: (stale, run_all))
    monkeypatch.setenv("LEAF_CHANGED_PATHS", json.dumps([test_file]))
    assert sid in _ids(runner, suites, document)
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["web/src/App.jsx"]')
    monkeypatch.setenv("LEAF_PRIORITY_SUITES", sid)
    assert sid in _ids(runner, suites, document)
    monkeypatch.delenv("LEAF_PRIORITY_SUITES")
    document["prerequisites"] = {"web-build": [sid]}
    assert sid in _ids(runner, suites, document)
    document["prerequisites"] = {}
    wild = dict(records, **{sid: frozenset({"*"})})
    monkeypatch.setattr(runner, "load_pr_tier_suite_reads", lambda: (wild, run_all))
    assert sid in _ids(runner, suites, document)


def test_read_records_load_from_trusted_sha_not_candidate(runner, monkeypatch, tmp_path):
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,
                          text=True, check=True).stdout.strip()
    monkeypatch.setenv("TRUSTED_SHA", head)
    records, run_all = runner.load_pr_tier_suite_reads()
    assert "server/requirements.txt" in run_all and "server" in records["server-sip-r3a-graph"]
    monkeypatch.setattr(runner, "REPO", tmp_path)  # candidate copy absent: git still reads
    with pytest.raises(subprocess.CalledProcessError):
        runner.load_pr_tier_suite_reads()  # tmp_path is not a repository
    monkeypatch.setenv("TRUSTED_SHA", "not-a-sha")
    with pytest.raises(ValueError):
        runner.load_pr_tier_suite_reads()


def test_deferred_scope_adds_real_direct_ownership(runner, monkeypatch, deferred_case):
    suites, document = deferred_case
    scopes = dict(runner.PR_TIER_DEFERRED_SCOPES)
    scopes["web-studio-panels-proof"] = ((), ())
    monkeypatch.setattr(runner, "PR_TIER_DEFERRED_SCOPES", scopes)
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["web/e2e/campaign-panel.spec.mjs"]')
    assert "web-studio-panels-proof" in {s.id for s in runner.select_pr_tier(suites, document)}


@pytest.mark.parametrize("changed", [["server/site.py"], ["platform/auth.py"],
                                    ["docs/ci.md", "README.md"]])
def test_non_web_pr_bounds_all_real_web_shards_without_changing_catalog(
        runner, monkeypatch, changed):
    suites = runner.build_suites()
    fingerprint = runner.catalog_fingerprint(suites)
    document = json.loads((ROOT / "scripts/ci/pr-tier.json").read_text(encoding="utf-8"))
    monkeypatch.setenv("LEAF_CHANGED_PATHS", json.dumps(changed))
    monkeypatch.delenv("LEAF_PRIORITY_SUITES", raising=False)
    observed = runner.select_pr_tier(suites, document)
    ran = [s.id for s in observed]
    assert set(document["suite_ids"]) <= set(ran)
    assert set(runner.PR_TIER_PREREQUISITES) <= set(ran)
    originals = {s.id: s for s in suites}
    bounded = []
    for suite in observed:
        original = originals[suite.id]
        if suite.id in runner._WEB_VITEST_IDS:
            identities = [reason.removeprefix("fail30:") for reason in document["reasons"][suite.id]
                          if reason.startswith("fail30:")]
            paths = suite.argv[len(original.argv):]
            assert len(paths) == len(identities) == 22
            assert {runner.pr_tier_path("web/" + path) for path in paths} == set(identities)
            assert all((ROOT / "web" / path).is_file() for path in paths)
            assert suite.argv[:len(original.argv)] == original.argv
            assert suite == runner.replace(original, argv=suite.argv)
            assert suite is not original
            bounded.append(suite.id)
        else:
            assert suite is original
    assert len(bounded) == 6
    assert fingerprint == runner.catalog_fingerprint(suites)


@pytest.fixture
def web_catcher_case(runner, monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "REPO", tmp_path)
    monkeypatch.setattr(runner, "WEB", tmp_path / "web")
    source = tmp_path / "web/src"
    source.mkdir(parents=True)
    (source / "catcher.test.js").write_text("", encoding="utf-8")
    suites = [runner.Suite(f"web-vitest-{shard}", "web tests", "vitest", runner.WEB,
                           ["npm", "run", "test:unit", "--", f"--shard={shard}/3", "--maxWorkers=2"], 1)
              for shard in range(1, 4)]
    suites += [runner.Suite("harness-vitest", "harness tests", "vitest", tmp_path / "harness",
                            ["npm", "test"], 1)]
    document = dict(schema=runner.PR_TIER_SCHEMA, enabled=True,
                    suite_ids=[s.id for s in suites], catalog_suite_ids=[s.id for s in suites],
                    reasons={s.id: ["fail30:web/src/catcher.test", "proposal"] for s in suites})
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["server/site.py"]')
    monkeypatch.delenv("LEAF_PRIORITY_SUITES", raising=False)
    return suites, document, source


@pytest.mark.parametrize("changed", [
    ["web/src/app.js"], ["web/README.md"], ["scripts/ci.md"], [".github/workflows/ci.yml"],
    [".codebuild/ci.sh"], ["package.json"], ["package-lock.json"], ["pyproject.toml"],
    ["vitest.config.js"], ["tsconfig.json", "server/site.py"], ["main.py"],
    ["tests/test_gate.py"], ["unknown/path.md"], ["server/../web/src/app.js"],
    ["/server/site.py"], ["./server/site.py"], ["server//site.py"], ["server/"],
    [r"server\site.py"], ["server/site.py\n"], ["server/.config"], [], [None], [123],
    "not-json", None,
])
def test_web_catchers_keep_full_commands_for_closure_or_unknown_paths(
        runner, monkeypatch, web_catcher_case, changed):
    suites, document, _ = web_catcher_case
    if changed is None:
        def unavailable():
            raise ValueError("PR changed paths unavailable")
        monkeypatch.setattr(runner, "pr_tier_changed_paths", unavailable)
    else:
        monkeypatch.setenv("LEAF_CHANGED_PATHS", changed if isinstance(changed, str) else json.dumps(changed))
    selected = runner.select_pr_tier(suites, document)
    assert selected == suites
    assert all(actual is original for actual, original in zip(selected, suites))


@pytest.mark.parametrize("bad", ["missing", "mapping", "no-suite", "empty", "string", "number",
                                 "no-catchers", "empty-catcher", "escape", "absolute", "non-test",
                                 "extension", "absent", "ambiguous", "mixed", "symlink"])
def test_invalid_catcher_metadata_keeps_original_web_command(runner, web_catcher_case, bad):
    suites, document, source = web_catcher_case
    if bad == "missing":
        document.pop("reasons")
    elif bad == "mapping":
        document["reasons"] = []
    elif bad == "no-suite":
        document["reasons"] = {}
    else:
        reasons = {
            "empty": [], "string": "fail30:web/src/catcher.test", "number": [123],
            "no-catchers": ["proposal"], "empty-catcher": ["fail30:"],
            "escape": ["fail30:web/src/../catcher.test"],
            "absolute": ["fail30:/web/src/catcher.test"],
            "non-test": ["fail30:web/src/catcher"],
            "extension": ["fail30:web/src/catcher.test.js"],
            "absent": ["fail30:web/src/missing.test"],
            "mixed": ["fail30:web/src/catcher.test", "fail30:web/src/missing.test"],
        }.get(bad, ["fail30:web/src/catcher.test"])
        for suite in suites:
            document["reasons"][suite.id] = reasons
    if bad == "ambiguous":
        (source / "catcher.test.jsx").write_text("", encoding="utf-8")
    elif bad == "symlink":
        outside = source.parents[1] / "outside.test.js"
        outside.write_text("", encoding="utf-8")
        (source / "catcher.test.js").unlink()
        try:
            (source / "catcher.test.js").symlink_to(outside)
        except OSError:
            pytest.skip("symlinks unavailable")
    selected = runner.select_pr_tier(suites, document)
    assert selected == suites
    assert all(actual is original for actual, original in zip(selected, suites))


def test_web_catcher_selection_keeps_new_priority_and_prerequisite_suites(
        runner, monkeypatch, web_catcher_case):
    suites, document, _ = web_catcher_case
    extras = [runner.Suite(sid, sid, "pytest", runner.REPO / "server",
                           [sys.executable, "-m", "pytest", f"tests/test_{sid}.py"], 1)
              for sid in ("new-suite", "priority", "dependency")]
    document["catalog_suite_ids"].extend(["priority", "dependency"])
    document["prerequisites"] = {"web-vitest-1": ["dependency"]}
    monkeypatch.setenv("LEAF_PRIORITY_SUITES", '["priority"]')
    selected = runner.select_pr_tier(suites + extras, document)
    assert [s.id for s in selected] == [s.id for s in suites + extras]
    assert all(s.argv[-1] == "src/catcher.test.js" for s in selected[:3])
    assert all(s is original for s, original in zip(selected[3:], (suites + extras)[3:]))


def test_full_mode_never_resolves_or_bounds_catchers(runner, monkeypatch, tmp_path, web_catcher_case):
    suites, _, _ = web_catcher_case
    monkeypatch.setattr(runner, "pr_tier_web_catchers", lambda *a: pytest.fail("full mode bounded catchers"))
    observed = []
    rc, ran, data = invoke(runner, monkeypatch, tmp_path, suites=suites, observed=observed)
    assert rc == 0 and ran == [s.id for s in suites]
    assert all(s is original for s, original in zip(observed, suites))
    assert "mode" not in data


def test_bounded_catchers_keep_actual_counts_and_original_catalog_fingerprint(
        runner, monkeypatch, tmp_path, web_catcher_case):
    suites, document, _ = web_catcher_case
    fingerprint = runner.catalog_fingerprint(suites)
    observed = []
    rc, ran, data = invoke(runner, monkeypatch, tmp_path, document, suites=suites, observed=observed)
    assert rc == 0 and ran == [s.id for s in suites]
    assert all(s.argv[-1] == "src/catcher.test.js" for s in observed[:3])
    assert data["catalog_fingerprint"] == fingerprint == runner.catalog_fingerprint(suites)
    assert data["executed_total"] == len(ran)
    assert all(entry["got"] == "1" and entry["executed"] == 1 for entry in data["results"])


def test_pr_diff_uses_base_and_both_rename_paths(runner, monkeypatch):
    monkeypatch.delenv("LEAF_CHANGED_PATHS", raising=False)
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", "PULL_REQUEST_UPDATED")
    monkeypatch.setenv("LEAF_CI_LAST_JUDGED_SHA", "invalid-main-baseline")
    monkeypatch.setenv("TRUSTED_SHA", "c" * 40)
    calls = []

    def diff(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout="server/tests/old.py\0server/tests/new.py\0")

    monkeypatch.setattr(runner.subprocess, "run", diff)
    assert runner.pr_tier_changed_paths() == ["server/tests/old.py", "server/tests/new.py"]
    assert "--no-renames" in calls[0][0]
    assert "c" * 40 + "...HEAD" in calls[0][0]


def test_tier_that_runs_entire_catalog_still_cannot_mint_full_proof(runner, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("LEAF_CHANGED_PATHS", "[]")
    suites = stub_suites(runner)
    document = policy_for(suites)
    document["suite_ids"] = document["catalog_suite_ids"]
    rc, ran, data = invoke(runner, monkeypatch, tmp_path, document)
    assert rc == 0 and len(ran) == len(suites)
    proof = tmp_path / "proof.json"
    monkeypatch.setattr(runner, "emit_gate_proof", lambda *a, **kw: pytest.fail("tier minted proof"))
    monkeypatch.setattr(sys, "argv", ["run-all-gates.py", "--verify-shard-results", str(tmp_path),
                                    "--emit-proof", str(proof)])
    assert runner.main() == 1
    assert "mode=tier cannot prove a full gate" in capsys.readouterr().out
    assert not proof.exists()


def test_enabled_tier_cannot_be_narrowed_with_only(runner, monkeypatch, tmp_path, capsys):
    rc, ran, _ = invoke(runner, monkeypatch, tmp_path, policy_for(stub_suites(runner)),
                        flags=["--only", "healthy"])
    assert rc == 2 and not ran
    assert "mode=tier cannot combine" in capsys.readouterr().out


def test_ci_final_receipt_uses_actual_tier_result(tmp_path):
    source = (ROOT / ".codebuild/ci.sh").read_text(encoding="utf-8")
    block = source.split("# LEAF_TIER_RESULT_BEGIN\n", 1)[1].split("# LEAF_TIER_RESULT_END", 1)[0]
    finalize = source.split("<<'LEAF_SELECTION_FINALIZE'\n", 1)[1].split(
        "\nLEAF_SELECTION_FINALIZE", 1)[0]
    manifest = finalize[finalize.index('if sys.argv[3] == "1" and '):]
    assert 'detail.get("selection_source") != "pr-tier"' in manifest
    result_path = tmp_path / "gate-result.json"

    def redirected_path(path):
        assert path == "/tmp/gate-results/gate-result.json"
        return result_path

    for mode in (None, "tier"):
        payload = dict(suite_ids=["tier-member", "changed"])
        if mode:
            payload["mode"] = mode
        result_path.write_text(json.dumps(payload), encoding="utf-8")
        detail = dict(execution_mode="full", selection_mode="shadow", executed_suite_ids=["all"],
                      head_sha="a" * 40)
        namespace = dict(json=json, Path=redirected_path, detail=detail)
        exec(compile(block, "ci-tier-result", "exec"), namespace)
        namespace.update(sys=SimpleNamespace(argv=["finalize", str(tmp_path), "0", "1"]),
                         out=tmp_path, subprocess=SimpleNamespace(
                             run=lambda *a, **kw: pytest.fail("tier invoked full-run manifest")))
        if mode == "tier":
            assert detail["head_sha"] == "a" * 40
            assert detail["execution_mode"] == detail["selection_mode"] == "selected"
            assert detail["selection_source"] == "pr-tier"
            assert detail["executed_suite_ids"] == payload["suite_ids"]
            assert detail["expanded_suite_ids"] == payload["suite_ids"]
            # Even traced tiers must skip the manifest producer entirely.
            exec(compile(manifest, "ci-tier-manifest", "exec"), namespace)
            assert not (tmp_path / "full-run.json").exists()
        else:
            assert detail == dict(execution_mode="full", selection_mode="shadow", executed_suite_ids=["all"],
                                  head_sha="a" * 40)
            # A traced ordinary run still enters manifest production and requires its helper.
            with pytest.raises(ValueError, match="manifest_helper_unavailable"):
                exec(compile(manifest, "ci-full-manifest", "exec"), namespace)


def test_ci_tier_activation_precedes_startup_and_preserves_selection_mode():
    source = (ROOT / ".codebuild/ci.sh").read_text(encoding="utf-8")
    predicate = 'pr_tier_active="$(python3 -I -B scripts/ci/build_pr_tier.py --active scripts/ci/pr-tier.json)"'
    export = "export LEAF_SELECTION_EXECUTION_MODE=selected"
    startup = 'echo "LEAF_EVENT $(python3 -I -c '
    assert source.count(predicate) == 1
    assert source.index(predicate) < source.index(export) < source.index(startup)
    activation = source.split("# LEAF_PR_TIER_ACTIVATION_BEGIN\n", 1)[1].split(
        "# LEAF_PR_TIER_ACTIVATION_END", 1)[0]
    assert "selection_mode=" not in activation
    gate = source.split("gate_tier_args=()\n", 1)[1].split('\necho "LEAF_EVENT gate ', 1)[0]
    assert 'if [[ "$pr_tier_active" == 1 ]]; then' in gate
    assert "CODEBUILD_WEBHOOK_EVENT" not in gate


@pytest.mark.skipif(not shutil.which("bash"), reason="CI startup execution requires bash")
@pytest.mark.parametrize("event,policy,selection_mode,expected", [
    ("PULL_REQUEST_CREATED", "enabled", "full", "selected"),
    ("PULL_REQUEST_UPDATED", "enabled", "full", "selected"),
    ("PULL_REQUEST_REOPENED", "enabled", "full", "selected"),
    ("PUSH", "enabled", "full", "full"),
    ("MAIN_PUSH", "enabled", "full", "selected"),
    ("MAIN_PUSH_NO_BASELINE", "enabled", "full", "full"),
    ("", "enabled", "full", "full"),
    ("PULL_REQUEST_MERGED", "enabled", "full", "full"),
    ("PULL_REQUEST_UPDATED", "disabled", "full", "full"),
    ("PULL_REQUEST_UPDATED", "missing", "full", "full"),
    ("PULL_REQUEST_UPDATED", "malformed", "full", "full"),
    ("PULL_REQUEST_UPDATED", "invalid-ids", "full", "full"),
    ("PUSH", "enabled", "selected", "selected"),
    ("PULL_REQUEST_UPDATED", "disabled", "shadow", "shadow"),
])
@pytest.mark.skipif(sys.platform != "linux", reason="CI shell assertions require the Linux producer environment")
def test_ci_startup_reports_actual_execution_mode(runner, tmp_path, event, policy, selection_mode, expected):
    source = (ROOT / ".codebuild/ci.sh").read_text(encoding="utf-8")
    activation = source.split("# LEAF_PR_TIER_ACTIVATION_BEGIN\n", 1)[1].split(
        "# LEAF_PR_TIER_ACTIVATION_END", 1)[0]
    path = tmp_path / "policy.json"
    document = policy_for(stub_suites(runner), enabled=policy != "disabled")
    if policy == "invalid-ids":
        document["suite_ids"] = "tier-member"
    if policy != "missing":
        path.write_text("{" if policy == "malformed" else json.dumps(document), encoding="utf-8")
    activation = activation.replace("--active scripts/ci/pr-tier.json", "--active " + shlex.quote(path.as_posix()))
    start = source.index('echo "LEAF_EVENT $(python3 -I -c ')
    startup = source[start:source.index('echo "LEAF_T start setup ', start)]
    script = tmp_path / "startup.sh"
    script.write_text('set -euo pipefail\nselection_mode=' + selection_mode + "\n" + activation + startup
                      + '\nprintf "selection_mode=%s\\n" "$selection_mode"\n', encoding="utf-8")
    env = {key: value for key, value in os.environ.items()
           if key not in ("BASH_ENV", "LEAF_CI_FULL", "CODEBUILD_WEBHOOK_HEAD_REF",
                          "CODEBUILD_RESOLVED_SOURCE_VERSION", "LEAF_CI_LAST_JUDGED_SHA")}
    env["CODEBUILD_WEBHOOK_EVENT"] = event
    if event.startswith("MAIN_PUSH"):
        env["CODEBUILD_WEBHOOK_EVENT"] = "PUSH"
        env["CODEBUILD_WEBHOOK_HEAD_REF"] = "refs/heads/main"
        for name, ref in (("CODEBUILD_RESOLVED_SOURCE_VERSION", "HEAD"),
                          ("LEAF_CI_LAST_JUDGED_SHA", "HEAD^")):
            env[name] = subprocess.run(["git", "rev-parse", ref], cwd=ROOT, check=True,
                                       capture_output=True, text=True).stdout.strip()
        if event == "MAIN_PUSH_NO_BASELINE":
            env.pop("LEAF_CI_LAST_JUDGED_SHA")
    result = subprocess.run([shutil.which("bash"), script.as_posix()], env=env, cwd=ROOT,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("LEAF_EVENT event=")
    assert f"mode={expected}" in lines[0].split()
    assert lines[1] == "selection_mode=" + selection_mode


@pytest.mark.skipif(not shutil.which("bash"), reason="CI gate argument execution requires bash")
@pytest.mark.parametrize("event", ["PULL_REQUEST_CREATED", "PULL_REQUEST_UPDATED", "PULL_REQUEST_REOPENED",
                                   "PUSH", "pin", "PULL_REQUEST_MERGED"])
@pytest.mark.skipif(sys.platform != "linux", reason="CI shell assertions require the Linux producer environment")
def test_ci_committed_policy_runs_pr_and_valid_main_tier_but_keeps_pin_full(
        runner, monkeypatch, tmp_path, capsys, event):
    source = (ROOT / ".codebuild/ci.sh").read_text(encoding="utf-8")
    activation = source.split("# LEAF_PR_TIER_ACTIVATION_BEGIN\n", 1)[1].split(
        "# LEAF_PR_TIER_ACTIVATION_END", 1)[0]
    block = source.split("gate_tier_args=()\n", 1)[1].split('\necho "LEAF_EVENT gate ', 1)[0]
    env = {key: value for key, value in os.environ.items()
           if key not in ("BASH_ENV", "CODEBUILD_WEBHOOK_EVENT", "LEAF_PROOF_TRUSTED_SHA", "LEAF_CI_FULL",
                          "CODEBUILD_WEBHOOK_HEAD_REF", "CODEBUILD_RESOLVED_SOURCE_VERSION",
                          "LEAF_CI_LAST_JUDGED_SHA")}
    if event == "pin":
        env["LEAF_PROOF_TRUSTED_SHA"] = "c" * 40
    else:
        env["CODEBUILD_WEBHOOK_EVENT"] = event
    if event == "PUSH":
        def revision(ref):
            return subprocess.run(["git", "rev-parse", ref], cwd=ROOT, check=True,
                                  capture_output=True, text=True).stdout.strip()

        env.update(CODEBUILD_WEBHOOK_HEAD_REF="refs/heads/main",
                   CODEBUILD_RESOLVED_SOURCE_VERSION=revision("HEAD"),
                   TRUSTED_SHA=revision("HEAD"), LEAF_CI_LAST_JUDGED_SHA=revision("HEAD^"))
    command = ('set -euo pipefail\nselection_mode=full\n' + activation + '\ngate_tier_args=()\n'
               + block + '\nprintf "%s\\n" "${gate_tier_args[@]}"')
    result = subprocess.run([shutil.which("bash"), "-c", command], env=env, cwd=ROOT,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    is_tier = event in {"PULL_REQUEST_CREATED", "PULL_REQUEST_UPDATED", "PULL_REQUEST_REOPENED", "PUSH"}
    assert result.stdout.split() == (["--tier-file", "scripts/ci/pr-tier.json"] if is_tier else [])

    catalog = runner.selection_catalog(ROOT)
    # Keep real catalog ownership while replacing suite execution with inert results.
    suites = [runner.Suite(r["id"], r["label"], r["kind"], ROOT / r["cwd"], r["command"], 1)
              for r in catalog["suites"]]
    current_ids = {r["id"] for r in catalog["suites"]}
    document = json.loads((ROOT / "scripts/ci/pr-tier.json").read_text(encoding="utf-8"))
    assert document["enabled"] is True
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["server/tests/test_autofill_adapter.py"]')
    monkeypatch.setenv("LEAF_PRIORITY_SUITES", '["server-auth"]')
    monkeypatch.setattr(runner, "emit_gate_proof", lambda *a, **kw: pytest.fail("tier minted proof"))
    rc, ran, data = invoke(runner, monkeypatch, tmp_path, "committed" if is_tier else None, suites=suites)
    assert rc == 0
    if is_tier:
        assert {"server-adapter-autofill", "server-auth"}.isdisjoint(document["suite_ids"])
        expected = ((set(document["suite_ids"]) & current_ids)
                    | (current_ids - set(document["catalog_suite_ids"]))
                    | {"server-adapter-autofill", "server-auth"})
        assert set(ran) == expected < current_ids
        assert set(runner.PR_TIER_PREREQUISITES) <= set(ran)
        assert data["mode"] == data["execution_mode"] == data["selection_mode"] == "tier"
        assert all(entry["mode"] == "tier" for entry in data["results"])
        proof = tmp_path / "proof.json"
        monkeypatch.setattr(sys, "argv", ["run-all-gates.py", "--verify-shard-results", str(tmp_path),
                                        "--emit-proof", str(proof)])
        assert runner.main() == 1
        assert "mode=tier cannot prove a full gate" in capsys.readouterr().out
        assert not proof.exists()
    else:
        assert set(ran) == current_ids
        assert "mode" not in data
        assert "tier" not in data["selection"]


def test_committed_historical_policy_is_enabled_and_compatible(generator, runner):
    path = ROOT / "scripts/ci/pr-tier.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    catalog = runner.selection_catalog(ROOT)
    assert document["enabled"] is True
    assert runner.load_pr_tier(path) == document
    assert "web-version-restore-proof" in document["suite_ids"]
    assert "web-async-author-stage" not in document["suite_ids"]
    assert "web-async-author-stage" not in document["reasons"]
    # Evidence inputs are copied into the task worktree, not shipped with CI.
    paths = [ROOT / name for name in ("pr-tier-proposal.json", "fail30.json", "sentinels-strict.json")]
    if all(path.is_file() for path in paths):
        assert generator.generate(*paths, catalog=catalog, enabled=True) == document


def test_committed_pr_tier_covers_full_live_catalog_and_normalizes_owned_paths(runner):
    suites = runner.build_suites()
    live_ids = {s.id for s in suites}
    document = json.loads((ROOT / "scripts/ci/pr-tier.json").read_text(encoding="utf-8"))
    assert set(document["catalog_suite_ids"]) == live_ids
    for row in runner.web_family_rows(suites):
        owned = runner.pr_tier_owned_paths(row)
        assert all(".." not in path.split("/") for path in owned), (row["id"], owned[:3])
    x07_row = next(r for r in runner.web_family_rows(suites) if r["id"] == "server-x07-offline")
    assert runner.pr_tier_owns(x07_row, "tools/xbench/tests/test_x07_audit_backup_restore.py")


@pytest.mark.parametrize("changed_path,expected_sid", [
    ("server/x04_intake.py", "server-x04-intake-selection"),
    ("server/x04_intake.py", "server-x04-intake-selection-2"),
    ("server/x04_intake.py", "server-x04-intake-selection-3"),
    ("server/x04_intake.py", "server-x04-intake-selection-4"),
    ("server/dxf_intake.py", "server-x04-intake-selection"),
    ("tools/xbench/x07_profile_workflow.py", "server-x07-offline"),
    ("tools/xbench/tests/x07_role_diff_adapter_dom.cjs", "server-x07-offline"),
    ("tools/xbench/x12_layers.py", "tools-x12-offline"),
    ("server/branch_tools/tenant_publish.py", "server-tenant-publish"),
    ("scripts/investor_demo_link.py", "scripts-investor-demo-link"),
])
def test_committed_pr_tier_path_rules_select_heavy_and_new_suites(
        runner, monkeypatch, changed_path, expected_sid):
    suites = runner.build_suites()
    document = json.loads((ROOT / "scripts/ci/pr-tier.json").read_text(encoding="utf-8"))
    assert expected_sid not in document["suite_ids"]
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", "PULL_REQUEST_UPDATED")
    monkeypatch.delenv("TRUSTED_SHA", raising=False)
    monkeypatch.delenv("LEAF_PRIORITY_SUITES", raising=False)
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["docs/ci.md"]')
    unrelated = {s.id for s in runner.select_pr_tier(suites, document)}
    assert expected_sid not in unrelated
    monkeypatch.setenv("LEAF_CHANGED_PATHS", json.dumps([changed_path]))
    related = {s.id for s in runner.select_pr_tier(suites, document)}
    assert expected_sid in related


# Merge-train breaks of 2026-12-02 (#4023, #4028, #4033) and train 10 of 2026-12-03:
# tier mode skipped these suites
# for the PRs that broke them, so each (changed path, suite) pair must select its suite.
@pytest.mark.parametrize("changed_path,expected_sid", [
    ("server/solar_nec.py", "server-solar-tool-nec-conduit-fill"),
    ("server/solar_sizing_client.py", "scripts-solar-w1-studio-solve"),
    ("server/solar_sizing_client.py", "server-w1-solve-split"),
    ("server/routers/sessions.py", "server-agent-e2e"),
    ("server/solar_sizing_client.py", "server-solar-tool-electrical-schedules"),
    ("server/solar_sizing_client.py", "scripts-proof-project-sizing"),
    ("server/solar_sizing_client.py", "server-solar-ground-admission"),
])
def test_tier_selects_suites_behind_known_train_breaks(runner, monkeypatch, changed_path, expected_sid):
    suites = runner.build_suites()
    document = json.loads((ROOT / "scripts/ci/pr-tier.json").read_text(encoding="utf-8"))
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", "PULL_REQUEST_UPDATED")
    monkeypatch.delenv("TRUSTED_SHA", raising=False)
    monkeypatch.delenv("LEAF_PRIORITY_SUITES", raising=False)
    monkeypatch.setenv("LEAF_CHANGED_PATHS", json.dumps([changed_path]))
    assert expected_sid in {s.id for s in runner.select_pr_tier(suites, document)}


def test_solar_sizing_client_change_selects_every_traced_reader(runner, monkeypatch):
    suites = runner.build_suites()
    document = json.loads((ROOT / "scripts/ci/pr-tier.json").read_text(encoding="utf-8"))
    reads = json.loads((ROOT / ".codebuild/suite-reads.json").read_text(encoding="utf-8"))["suites"]
    changed_path = "server/solar_sizing_client.py"
    readers = {sid for sid in document["catalog_suite_ids"]
               if sid in reads and changed_path in reads[sid]["files"]}
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", "PULL_REQUEST_UPDATED")
    monkeypatch.delenv("TRUSTED_SHA", raising=False)
    monkeypatch.delenv("LEAF_PRIORITY_SUITES", raising=False)
    monkeypatch.setenv("LEAF_CHANGED_PATHS", json.dumps([changed_path]))
    selected = {s.id for s in runner.select_pr_tier(suites, document)}
    assert readers <= selected, sorted(readers - selected)


@pytest.mark.parametrize("bad_rules", [
    [], {"absent-suite": ["server/a.py"]}, {"tier-member": []},
    {"tier-member": ["/abs/path.py"]}, {"tier-member": ["server/../escape.py"]},
])
def test_load_pr_tier_rejects_invalid_path_rules(runner, tmp_path, bad_rules):
    suites = stub_suites(runner)
    document = policy_for(suites)
    document["path_rules"] = bad_rules
    path = tmp_path / "bad-tier.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert runner.load_pr_tier(path, quiet=True) is None


@pytest.mark.skipif(sys.platform != "linux", reason="CI shell assertions require the Linux producer environment")
def test_owned_ci_tests_pass_with_ambient_explicit_full():
    if os.environ.get("LEAF_CI_FULL") == "1":
        pytest.skip("Already running with ambient explicit full")
    result = subprocess.run(
        [sys.executable, "-P", "-m", "pytest", "tests/test_pr_tier.py", "tests/test_codebuild_ci_script.py",
         "-q", "-p", "no:cacheprovider", "-k", "not ambient_explicit_full"],
        cwd=ROOT, env=dict(os.environ, LEAF_CI_FULL="1"),
        capture_output=True, text=True, timeout=600)
    assert result.returncode == 0, result.stdout[-10000:] + result.stderr[-10000:]


# --------------------------------------------------------------------------- #
# Wave 5A: PR-only scopes. Heavy family suites keep tier membership (main and
# every fallback still run them) but a PR runs them only when its diff reaches
# their family. Each archetype replays the committed tier with and without
# pr_scopes, so the before/after delta is measured on the real catalog.

WEB_VITEST = {f"web-vitest-{shard}" for shard in range(1, 7)}
MOCKED_BROWSER = {"web-studio-panels-proof", "web-studio-panels-proof-2", "web-version-restore-proof",
                  "web-version-restore-proof-2", "web-author-quota-gate", "web-async-author-stage"}
FULL_STACK = {"studio-walk-regressions", "web-link-service-flow", "web-demo-gate"}
HEAVY_WEB_CHECKS = {"web-staging-fixes-check", "web-app-wiring", "web-walk-unit"}
HARNESS_FAMILY = {"harness-vitest", "harness-tsc-noemit", "harness-audit-high",
                  "harness-project-photo-assignment-caller"}
PLATFORM_FAMILY = {"platform", "platform-static"}
HEAVY_BACKEND = {"server-lab-worker", "server-lab-runs", "server-solar-frames-piles", "server-sip-r3b-tools",
                 "server-entity-scope-binding", "server-native-preview-remote",
                 "scripts-solar-w1-studio-string-delete", "gate-runner-selftest", "executor"}
# PR #4139: Vitest specs only plus the Vitest-only setup file.
PR4139_LIKE = ["web/src/api.planJob.test.js", "web/src/cadedit/offset.test.js",
               "web/src/components/AddonsPanel.test.jsx", "web/src/site/drawingCockpit.test.jsx",
               "web/vitest.setup.js"]


@pytest.fixture
def committed_pr(runner, monkeypatch):
    suites = runner.build_suites()
    document = json.loads((ROOT / "scripts/ci/pr-tier.json").read_text(encoding="utf-8"))
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", "PULL_REQUEST_UPDATED")
    monkeypatch.setenv("LEAF_PR_FAMILY_FILTER", "0")
    for key in ("TRUSTED_SHA", "LEAF_PRIORITY_SUITES", "CODEBUILD_WEBHOOK_HEAD_REF"):
        monkeypatch.delenv(key, raising=False)

    def select(changed, *, scoped=True):
        policy = json.loads(json.dumps(document))
        if not scoped:
            policy.pop("pr_scopes")
        monkeypatch.setenv("LEAF_CHANGED_PATHS", json.dumps(changed))
        return {s.id for s in runner.select_pr_tier(suites, policy)}

    unconditional = (set(document["suite_ids"]) - set(document["pr_scopes"])
                     - set(runner.PR_TIER_DEFERRED_SCOPES))
    return document, select, unconditional


def test_committed_tier_scopes_heavy_families_but_keeps_membership(runner, generator):
    document = json.loads((ROOT / "scripts/ci/pr-tier.json").read_text(encoding="utf-8"))
    scopes = document["pr_scopes"]
    families = (WEB_VITEST | MOCKED_BROWSER | FULL_STACK | HEAVY_WEB_CHECKS | HARNESS_FAMILY
                | PLATFORM_FAMILY | HEAVY_BACKEND | {"web-build"})
    assert families <= set(scopes)
    # Membership is unchanged: main and every fallback still run each one.
    assert families - {"web-async-author-stage"} <= set(document["suite_ids"])
    assert set(scopes) - set(document["suite_ids"]) == {"web-async-author-stage"}
    reasons = document["reasons"]
    assert not [sid for sid in scopes if {"main-broke", "contract-keep"} & set(reasons.get(sid, ()))]
    assert all(scopes[sid] == list(generator.PR_SCOPE_FAMILIES[family])
               for sid, family in generator.PR_SCOPED_SUITES.items())
    # Every hard-harm sentinel left unconditional is cheap; heavy ones are scoped.
    timings = json.loads((ROOT / "scripts/ci/selected-suite-seconds.json").read_text(encoding="utf-8"))["seconds"]
    heavy = [sid for sid, why in reasons.items() if "hard-harm-sentinel" in why
             and sid not in scopes and (timings.get(sid) or 0) > 5]
    assert not heavy, heavy


def test_pr4139_web_test_only_diff_runs_web_vitest_and_sentinels_only(committed_pr):
    document, select, unconditional = committed_pr
    before, after = select(PR4139_LIKE, scoped=False), select(PR4139_LIKE)
    assert WEB_VITEST <= after
    assert unconditional <= after
    assert not (MOCKED_BROWSER | FULL_STACK | HEAVY_WEB_CHECKS | HARNESS_FAMILY | PLATFORM_FAMILY
                | HEAVY_BACKEND | {"web-build"}) & after
    assert (MOCKED_BROWSER - {"web-async-author-stage"}) | FULL_STACK | {"web-build", "harness-vitest"} <= before
    assert len(before) - len(after) >= 45, (len(before), len(after))


def test_web_component_diff_runs_build_and_browser_proofs_but_no_backend(committed_pr):
    _, select, unconditional = committed_pr
    after = select(["web/src/components/AddonsPanel.jsx"])
    assert WEB_VITEST | {"web-build"} | MOCKED_BROWSER | FULL_STACK | HEAVY_WEB_CHECKS <= after
    assert unconditional <= after
    assert not (HARNESS_FAMILY | PLATFORM_FAMILY | HEAVY_BACKEND) & after


def test_server_only_diff_skips_web_unit_build_mocked_proofs_harness_and_platform(committed_pr):
    _, select, unconditional = committed_pr
    before, after = select(["server/broker.py"], scoped=False), select(["server/broker.py"])
    assert not (WEB_VITEST | {"web-build", "web-stage-source-contracts"} | MOCKED_BROWSER
                | HEAVY_WEB_CHECKS | HARNESS_FAMILY | PLATFORM_FAMILY) & after
    # Unmocked full-stack walks and the backend family still run.
    assert FULL_STACK | (HEAVY_BACKEND - {"executor"}) <= after
    assert unconditional <= after
    assert len(after) < len(before)


def test_platform_only_diff_stays_on_platform_and_its_server_importers(committed_pr):
    _, select, unconditional = committed_pr
    after = select(["platform/access.py"])
    assert PLATFORM_FAMILY | {"server-lab-worker"} <= after
    assert not (WEB_VITEST | {"web-build"} | MOCKED_BROWSER | HEAVY_WEB_CHECKS | HARNESS_FAMILY) & after
    assert unconditional <= after


def test_harness_only_diff_stays_on_harness(committed_pr):
    _, select, unconditional = committed_pr
    after = select(["harness/src/redact.ts"])
    assert HARNESS_FAMILY <= after
    assert not (WEB_VITEST | {"web-build"} | MOCKED_BROWSER | HEAVY_WEB_CHECKS | PLATFORM_FAMILY
                | HEAVY_BACKEND) & after
    assert unconditional <= after


@pytest.mark.parametrize("changed", [
    ["package.json"], ["requirements.txt"], [".codebuild/ci.sh"], ["scripts/ci/pr-tier.json"],
    ["scripts/run-all-gates.py"], ["contract/assistant.schema.json"], ["unknown/file.py"],
    ["README.md"], ["web/src/App.jsx", "package.json"], ["server/broker.py", "scripts/start-leaf.py"],
])
def test_root_ci_contract_and_unknown_diffs_keep_every_scoped_suite(committed_pr, changed):
    document, select, _ = committed_pr
    after = select(changed)
    members = set(document["suite_ids"])
    assert (set(document["pr_scopes"]) & members) | DEFERRED_SUITES <= after
    assert after == select(changed, scoped=False) | ({"web-async-author-stage"} & after)


@pytest.mark.parametrize("changed", [PR4139_LIKE, ["server/broker.py"], ["harness/src/redact.ts"]])
def test_pr_scopes_never_narrow_main(runner, committed_pr, monkeypatch, changed):
    _, select, _ = committed_pr
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", "PUSH")
    monkeypatch.setenv("CODEBUILD_WEBHOOK_HEAD_REF", "refs/heads/main")
    monkeypatch.setattr(runner, "pr_tier_changed_paths", lambda: list(changed))
    assert select(changed) == select(changed, scoped=False)


def test_scope_retained_web_vitest_runs_full_command_not_catchers(runner, monkeypatch):
    # web/src/solar/solarFlowModel.test.js reads this server test, so a server diff
    # that touches it must run the full shards rather than the bounded fail30 catchers.
    suites = runner.build_suites()
    document = json.loads((ROOT / "scripts/ci/pr-tier.json").read_text(encoding="utf-8"))
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", "PULL_REQUEST_UPDATED")
    monkeypatch.delenv("TRUSTED_SHA", raising=False)
    monkeypatch.delenv("LEAF_PRIORITY_SUITES", raising=False)
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["server/tests/test_solar_solaredge_flow.py"]')
    originals = {s.id: s for s in suites}
    selected = {s.id: s for s in runner.select_pr_tier(suites, document)}
    assert WEB_VITEST <= selected.keys()
    assert all(selected[sid] is originals[sid] for sid in WEB_VITEST)


@pytest.mark.parametrize("patterns,path,expected", [
    (["web/"], "web/src/App.jsx", True),
    (["web/", "!web/**/*.test.js"], "web/src/a/b.test.js", False),
    (["web/", "!web/**/*.test.js"], "web/a.test.js", False),
    (["web/", "!web/**/*.test.js"], "web/src/App.jsx", True),
    (["web/", "!web/**/*.test.mjs", "web/src/app-wiring.test.mjs"], "web/src/app-wiring.test.mjs", True),
    (["web/", "!web/**/*.test.mjs", "web/src/app-wiring.test.mjs"], "web/src/other.test.mjs", False),
    (["web/", "!web/vitest.*"], "web/vitest.setup.js", False),
    (["web/", "!web/**/__snapshots__/*"], "web/src/x/__snapshots__/a.snap", False),
    (["!web/"], "web/src/App.jsx", False),
    (["server/tests/test_solar_ground_*"], "server/tests/test_solar_ground_admission.py", True),
    (["server/tests/test_solar_ground_*"], "server/tests/test_solar_project_solve.py", False),
])
def test_pr_scope_matching_is_last_match_wins(runner, patterns, path, expected):
    assert runner.pr_tier_scope_matches(patterns, path) is expected


@pytest.mark.parametrize("bad_scopes", [
    [], {"absent-suite": ["server/"]}, {"tier-member": []}, {"tier-member": "server/"},
    {"tier-member": ["!server/"]}, {"tier-member": ["/abs/"]}, {"tier-member": ["server/../x"]},
    {"tier-member": ["server\\x"]}, {"tier-member": ["server/", "!!x"]}, {"tier-member": ["server/", ""]},
    {"tier-member": ["server/", 7]},
])
def test_load_pr_tier_rejects_invalid_pr_scopes(runner, tmp_path, bad_scopes):
    suites = stub_suites(runner)
    document = policy_for(suites)
    document["pr_scopes"] = bad_scopes
    path = tmp_path / "bad-tier.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert runner.load_pr_tier(path, quiet=True) is None
    document["pr_scopes"] = {"tier-member": ["server/", "!server/tests/"]}
    path.write_text(json.dumps(document), encoding="utf-8")
    assert runner.load_pr_tier(path, quiet=True) == document


def test_pr_scoped_prerequisite_is_dropped_unless_declared(runner, monkeypatch):
    suites = stub_suites(runner)
    document = policy_for(suites)
    document["pr_scopes"] = {"web-build": ["web/"]}
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", "PULL_REQUEST_UPDATED")
    monkeypatch.delenv("LEAF_PRIORITY_SUITES", raising=False)
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["server/tests/test_changed.py"]')
    assert "web-build" not in {s.id for s in runner.select_pr_tier(suites, document)}
    document["prerequisites"] = {"tier-member": ["web-build"]}
    assert "web-build" in {s.id for s in runner.select_pr_tier(suites, document)}
    document["prerequisites"] = {}
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["web/src/App.jsx"]')
    assert "web-build" in {s.id for s in runner.select_pr_tier(suites, document)}
    monkeypatch.delenv("CODEBUILD_WEBHOOK_EVENT")
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["server/tests/test_changed.py"]')
    assert "web-build" in {s.id for s in runner.select_pr_tier(suites, document)}


def test_refresh_adds_new_suites_keeps_rules_and_scopes_by_root(generator, generation_inputs):
    _, _, _, catalog = generation_inputs
    rows = [r for r in catalog["suites"] if r["id"] not in ("healthy",)]
    tier = dict(schema=generator.SCHEMA, enabled=True,
                generated_from={"input_sha256s": {"proposal": "c" * 64}, "catalog_sha256": "0" * 64},
                catalog_suite_ids=sorted(r["id"] for r in rows) + ["gone"],
                suite_ids=["catcher", "gone"], reasons={"catcher": ["main-broke"], "gone": ["proposal"]},
                prerequisites={}, path_rules={"catcher": ["server/x.py"], "gone": ["server/y.py"]})
    scoped = {"web-build": "web-runtime", "web-version-restore-proof": "web-runtime"}
    original = generator.PR_SCOPED_SUITES
    generator.PR_SCOPED_SUITES = scoped
    try:
        document = generator.refresh_document(tier, catalog)
    finally:
        generator.PR_SCOPED_SUITES = original
    assert document["catalog_suite_ids"] == sorted(r["id"] for r in catalog["suites"])
    assert "gone" not in document["suite_ids"] and "gone" not in document["path_rules"]
    assert document["reasons"]["healthy"] == ["new-catalog-suite"]
    assert document["path_rules"] == {"catcher": ["server/x.py"]}
    assert document["pr_scopes"]["healthy"] == list(generator.PR_SCOPE_FAMILIES["server"])
    assert document["pr_scopes"]["web-build"] == list(generator.PR_SCOPE_FAMILIES["web-runtime"])
    assert "catcher" not in document["pr_scopes"]
    assert document["generated_from"] == {"input_sha256s": {"proposal": "c" * 64}, "catalog_sha256": "a" * 64}


def test_generator_refuses_to_scope_a_main_broke_suite(generator):
    with pytest.raises(ValueError, match="refusing to PR-scope web-build"):
        generator.pr_scopes_for({"web-build": ["main-broke"]}, {"web-build": {"cwd": "web"}})


def test_committed_tier_matches_refresh_of_itself(generator):
    path = ROOT / "scripts/ci/pr-tier.json"
    committed = path.read_text(encoding="utf-8")
    document = generator.refresh_document(json.loads(committed), generator.live_catalog())
    # The catalog fingerprint is provenance and differs by producer platform.
    document["generated_from"]["catalog_sha256"] = json.loads(committed)["generated_from"]["catalog_sha256"]
    assert json.dumps(document, indent=2, sort_keys=True) + "\n" == committed


def test_pr_scopes_and_read_record_deferral_compose_on_pr4139(runner, monkeypatch):
    suites = runner.build_suites()
    document = json.loads((ROOT / "scripts/ci/pr-tier.json").read_text(encoding="utf-8"))
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", "PULL_REQUEST_UPDATED")
    monkeypatch.delenv("LEAF_PR_FAMILY_FILTER", raising=False)
    for key in ("TRUSTED_SHA", "LEAF_PRIORITY_SUITES", "CODEBUILD_WEBHOOK_HEAD_REF"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LEAF_CHANGED_PATHS", json.dumps(PR4139_LIKE))
    combined = {s.id for s in runner.select_pr_tier(suites, document)}
    assert WEB_VITEST <= combined
    assert (READ_NEVER_DEFERRED - set(document["pr_scopes"])) <= combined
    assert not (MOCKED_BROWSER | FULL_STACK | HEAVY_WEB_CHECKS | HARNESS_FAMILY | PLATFORM_FAMILY
                | HEAVY_BACKEND | {"web-build"}) & combined
    assert len(combined) < 89
