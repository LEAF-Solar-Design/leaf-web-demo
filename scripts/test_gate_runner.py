"""Gate-runner self-test: the runner must never answer a different question
than the one it was asked — spawn failures stay retryable FAIL rows rather than
runner-killing exceptions, and the `--only` selection is the one that was typed.

WHY: on 2026-07-23 three consecutive full-gate runs died scoreboard-less
mid-suite (rows logged as bare EXIT:127 by the invoking wrapper). The runner
process itself was being killed externally, but the post-mortem also showed a
real latent hole: a spawn-time OSError from subprocess.run escaped run_suite
and would abort the whole gate with every remaining suite unreported. These
tests pin the repaired contract.

Registered as the `gate-runner-selftest` suite with cwd=scripts/ — running
`python -m pytest` from the repo root would put the stdlib-shadowing
`platform/` package on sys.path (same reason the platform suite runs from the
repo parent).
"""
from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parent
REPO = SCRIPTS.parent


@pytest.fixture(autouse=True)
def _isolate_nested_process_capture(monkeypatch):
    # This suite runs within the outer supervisor; its drills must stay untraced.
    monkeypatch.delenv("LEAF_PROCESS_CAPTURE_CONTEXT", raising=False)
    monkeypatch.delenv("LEAF_PROCESS_CAPTURE_OUT", raising=False)


_RUNNER_PATH = SCRIPTS / "run-all-gates.py"
_RUNNER_CODE = compile(_RUNNER_PATH.read_text(encoding="utf-8"), str(_RUNNER_PATH), "exec")


def _load_runner():
    mod = ModuleType("run_all_gates")
    mod.__file__ = str(_RUNNER_PATH)
    # dataclasses resolves the runner's string annotations (it uses
    # `from __future__ import annotations`) through sys.modules — an
    # unregistered module crashes @dataclass with a NoneType AttributeError.
    sys.modules["run_all_gates"] = mod
    exec(_RUNNER_CODE, mod.__dict__)
    return mod


def test_extracted_runner_list_needs_no_related_helper(tmp_path):
    extracted = tmp_path / "run-all-gates.py"
    shutil.copyfile(SCRIPTS / "run-all-gates.py", extracted)
    g = _load_runner()
    assert g.vitest_related_selection is None
    expected = g.selection_catalog(REPO)
    proc = subprocess.run(
        [sys.executable, "-B", str(extracted), "--list", "--catalog-root", str(REPO)],
        cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == expected
    assert list(tmp_path.iterdir()) == [extracted]


@pytest.mark.parametrize("suite_id", ["gate-runner-selftest", "merge-queue-workflow"])
@pytest.mark.parametrize("requested,cpu_limit,available,expected", [
    (None, None, 16, 4), ("12", "3", 8, 3), ("4", "8", 2.5, 2),
    ("0", "8", 8, 1), ("1", "8", 8, 1), ("broken", "8", 8, 1),
])
def test_gate_selftest_bounds_xdist_at_launch(
        tmp_path, monkeypatch, suite_id, requested, cpu_limit, available, expected):
    g = _load_runner()
    for key, value in [("LEAF_GATE_SELFTEST_WORKERS", requested), ("LEAF_CI_CPUS", cpu_limit)]:
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    monkeypatch.setattr(g, "_effective_cpus", lambda: available)
    suite = next(s for s in g.build_suites() if s.id == suite_id)
    catalog_argv = list(suite.argv)
    captured = []

    def child(argv, **_kwargs):
        captured.append(argv)
        return SimpleNamespace(returncode=0, stdout="999 passed in 1.00s\n", stderr="")

    monkeypatch.setattr(g.subprocess, "run", child)
    result = g.run_suite(suite, tmp_path, reporting_disabled=True)
    flags = ["-n", str(expected), "--dist", "worksteal"] if expected > 1 else []
    assert result.status == "PASS"
    assert captured == [catalog_argv + flags + ["--durations=0", "--durations-min=0"]]
    assert suite.argv == catalog_argv


@pytest.mark.parametrize("full_override", [False, True])
def test_web_vitest_missing_helper_or_full_override_keeps_full_command(
        tmp_path, monkeypatch, full_override):
    g = _load_runner()
    suite = next(s for s in g.build_suites() if s.id == "web-vitest-1")
    monkeypatch.setenv("LEAF_VITEST_VERIFIED_RELATED", "1")
    if full_override:
        monkeypatch.setenv("LEAF_CI_FULL", "1")
        monkeypatch.setattr(g, "load_vitest_related_selection", lambda: SimpleNamespace(
            collect=lambda *_a: pytest.fail("full override must bypass collection")))
    else:
        monkeypatch.delenv("LEAF_CI_FULL", raising=False)
        monkeypatch.setattr(g, "SCRIPTS_DIR", tmp_path / "absent")
        assert g.load_vitest_related_selection() is None
    captured = []

    def child(argv, **kw):
        captured.append((argv, kw["env"]))
        return SimpleNamespace(returncode=0, stdout="Tests  9999 passed (9999)\n", stderr="")

    monkeypatch.setattr(g.subprocess, "run", child)
    result = g.run_suite(suite, tmp_path, reporting_disabled=True)
    assert result.status == "PASS"
    expected_workers = g.resolve_vitest_max_workers(g._effective_cpus(), g._effective_mem_bytes())
    assert captured[0][0] == g._apply_vitest_max_workers(suite.argv, expected_workers)
    assert captured[0][1]["LEAF_VITEST_VERIFIED_RELATED"] == "0"
    assert result.vitest_selection["mode"] == "full"
    assert result.vitest_selection["reason"] == (
        "full_override" if full_override else "helper_unavailable")


@pytest.mark.parametrize("mode,output,rc,status", [
    ("related", "No test files found, exiting with code 0\n", 0, "PASS"),
    ("related", "No test files found, exiting with code 0\nError: collection failed", 0, "FAIL"),
    ("related", "No test files found, exiting with code 0\n", 1, "FAIL"),
    ("related", "Error: Failed to load test module\n", 1, "FAIL"),
    ("related", "", 0, "FAIL"),
    ("full", "No test files found, exiting with code 0\n", 0, "FAIL"),
    ("full", "Tests  1 passed (1)\n", 0, "FAIL"),
    ("related", "Tests  1 passed (1)\n", 0, "PASS"),
    ("related", "Tests  1 passed | 1 skipped (2)\n", 0, "FAIL"),
])
def test_web_related_execution_empty_errors_and_full_floors(
        tmp_path, monkeypatch, mode, output, rc, status):
    g = _load_runner()
    suite = next(s for s in g.build_suites() if s.id == "web-vitest-2")
    suite = g.replace(suite, expected=99, argv=[*suite.argv, "src/fail30.test.js"])
    original = list(suite.argv)
    fingerprint = g.catalog_fingerprint([suite])
    decision = {"base": "a" * 40, "mode": mode,
                "reason": "source_graph_and_readers" if mode == "related" else "global_input",
                "changed_count": 1, "reader_count": 1, "inputs": ["src/read.js"]}
    monkeypatch.setattr(g.load_vitest_related_selection(), "collect", lambda *_a: dict(decision))
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    monkeypatch.delenv("LEAF_CI_FULL", raising=False)
    captured = []

    def child(argv, **kw):
        captured.append(argv)
        assert kw["env"]["LEAF_VITEST_VERIFIED_RELATED"] == ("1" if mode == "related" else "0")
        return SimpleNamespace(returncode=rc, stdout=output, stderr="")

    monkeypatch.setattr(g.subprocess, "run", child)
    result = g.run_suite(suite, tmp_path, reporting_disabled=True)
    assert result.status == status
    assert result.vitest_selection["mode"] == mode
    assert suite.argv == original and g.catalog_fingerprint([suite]) == fingerprint
    expected_workers = g.resolve_vitest_max_workers(g._effective_cpus(), g._effective_mem_bytes())
    expected_argv = g._apply_vitest_max_workers(original, expected_workers)
    if mode == "related":
        assert captured[0][:3] == ["npx.cmd" if os.name == "nt" else "npx", "vitest", "related"]
        assert all(word in captured[0] for word in expected_argv[4:])
        assert "--run" in captured[0] and "--passWithNoTests" in captured[0]
    else:
        assert captured[0] == expected_argv
    assert "LEAF_VITEST_SELECTION " in result.log_path.read_text(encoding="utf-8")
    assert g.executed_count(result) == g.parse_vitest(output)["got"] - g.parse_vitest(output)["skipped"]


def test_related_reporting_options_are_vitest_options(tmp_path, monkeypatch):
    g = _load_runner()
    reporters = tmp_path / "reporters"
    reporters.mkdir()
    (reporters / "vitest-leaf.mjs").write_text("export default class Reporter {}", encoding="utf-8")
    monkeypatch.setenv("LEAF_TRUSTED_CI_DIR", str(reporters))
    suite = g.Suite("web-vitest-1", "web", "vitest", tmp_path / "web",
                    ["npm", "run", "test:unit", "--", "--shard=1/3"], 1)
    argv = g.load_vitest_related_selection().related_argv(suite.argv, ["src/read.test.js"])
    command = g.reporting_command(suite, argv, {"LEAF_TEST_REPORT_DIR": str(tmp_path / "out")})
    assert command[:len(argv)] == argv
    assert "--" not in command
    assert command[-2] == "--reporter=default"
    assert command[-1].startswith("--reporter=")


def test_stage_source_contracts_never_use_related_selection(tmp_path, monkeypatch):
    g = _load_runner()
    suite = next(s for s in g.build_suites() if s.id == "web-stage-source-contracts")
    monkeypatch.setattr(g.load_vitest_related_selection(), "collect",
                        lambda *_a: pytest.fail("stage contracts must run their fixed tests"))
    monkeypatch.setattr(g.subprocess, "run", lambda argv, **kw:
                        SimpleNamespace(returncode=0, stdout="Tests  1 passed (1)\n", stderr=""))
    result = g.run_suite(suite, tmp_path, reporting_disabled=True)
    assert result.status == "PASS" and result.vitest_selection == {}


def test_web_vitest_selection_is_collected_once_per_runner_process(tmp_path, monkeypatch):
    g = _load_runner()
    suites = [s for s in g.build_suites() if s.id in ("web-vitest-1", "web-vitest-2")]
    calls = []
    decision = {"base": "a" * 40, "mode": "related", "reason": "source_graph_and_readers",
                "changed_count": 1, "reader_count": 1, "inputs": ["src/read.test.js"]}

    def collect(*_a):
        calls.append(1)
        return dict(decision, inputs=list(decision["inputs"]))

    monkeypatch.setattr(g.load_vitest_related_selection(), "collect", collect)
    monkeypatch.delenv("LEAF_CI_FULL", raising=False)
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    captured = []

    def child(argv, **kw):
        captured.append(argv)
        return SimpleNamespace(returncode=0, stdout="Tests  1 passed (1)\n", stderr="")

    monkeypatch.setattr(g.subprocess, "run", child)
    for suite in suites:
        g.run_suite(suite, tmp_path, reporting_disabled=True)
    assert len(calls) == 1
    assert all(argv[1:3] == ["vitest", "related"] and "src/read.test.js" in argv for argv in captured)
    # run_suite edits its copy in place; the cached decision must stay intact.
    assert g.collect_vitest_selection_once(g.load_vitest_related_selection())["inputs"] == [
        "src/read.test.js"]
    assert len(calls) == 1
    monkeypatch.setenv("LEAF_VITEST_READER_SCOPE", "0")
    g.run_suite(suites[0], tmp_path, reporting_disabled=True)
    assert len(calls) == 2


@pytest.mark.parametrize("cpus,mem,override,expected", [
    (16.0, 32 * 2**30, None, 3), (16.0, 12 * 2**30, None, 3), (16.0, 10 * 2**30 - 1, None, 2),
    (16.0, 8 * 2**30, None, 2), (16.0, None, None, 2), (2.0, 32 * 2**30, None, 2),
    (16.0, 32 * 2**30, "1", 1), (16.0, 32 * 2**30, "4", 3),
])
def test_harness_vitest_workers_are_capped(monkeypatch, cpus, mem, override, expected):
    g = _load_runner()
    if override is None:
        monkeypatch.delenv("LEAF_VITEST_MAX_WORKERS", raising=False)
    else:
        monkeypatch.setenv("LEAF_VITEST_MAX_WORKERS", override)
    assert g.resolve_harness_vitest_max_workers(cpus, mem) == expected


def test_harness_vitest_run_appends_worker_cap_without_changing_catalog(tmp_path, monkeypatch):
    g = _load_runner()
    suite = next(s for s in g.build_suites() if s.id == "harness-vitest")
    original, fingerprint = list(suite.argv), g.catalog_fingerprint([suite])
    assert not any(str(a).startswith("--maxWorkers=") for a in original)
    monkeypatch.setattr(g, "_effective_mem_bytes", lambda *_a: 8 * 2**30)
    monkeypatch.delenv("LEAF_VITEST_MAX_WORKERS", raising=False)
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    captured = []

    def child(argv, **kw):
        captured.append(argv)
        return SimpleNamespace(returncode=0, stdout="Tests  9999 passed (9999)\n", stderr="")

    monkeypatch.setattr(g.subprocess, "run", child)
    g.run_suite(suite, tmp_path, reporting_disabled=True)
    assert captured[0][:len(original)] == original
    assert captured[0][len(original):] == ["--maxWorkers=2"]
    assert suite.argv == original and g.catalog_fingerprint([suite]) == fingerprint
    assert g._with_vitest_max_workers(["npm", "test"], 3) == ["npm", "test", "--", "--maxWorkers=3"]
    assert g._with_vitest_max_workers(["npm", "test", "--", "--maxWorkers=4"], 2) == [
        "npm", "test", "--", "--maxWorkers=2"]


@pytest.mark.parametrize("mode,empty,expected", [
    ("related", True, 0), ("related", False, 1), ("full", True, 1),
])
def test_related_empty_selection_round_trips_fanin(tmp_path, monkeypatch, mode, empty, expected):
    g = _load_runner()
    suite = next(s for s in g.build_suites() if s.id == "web-vitest-1")
    monkeypatch.setattr(g, "build_suites", lambda: [suite])
    decision = {"base": "a" * 40, "mode": mode, "reason": "source_graph_and_readers",
                "changed_count": 1, "reader_count": 1, "empty": empty}
    result = g.Result(suite, "PASS", "0", 0.1,
                      counts={"got": 0, "passed": 0, "skipped": 0}, vitest_selection=decision)
    g.write_result_json(str(tmp_path / "gate-result.json"), fingerprint=g.catalog_fingerprint([suite]),
                        total=1, shard_count=1, shard_index=0, selection="all", suites=[suite],
                        results=[result], attempts_by_id={suite.id: 1}, wall=0.1)
    payload = json.loads((tmp_path / "gate-result.json").read_text(encoding="utf-8"))
    assert payload["executed_total"] == 0
    assert payload["results"][0]["vitest_selection"] == decision
    assert g.verify_shard_results(tmp_path) == expected


def test_read_audit_unset_preserves_every_catalog_command_and_environment(tmp_path, monkeypatch):
    g = _load_runner()
    monkeypatch.delenv("LEAF_TRUSTED_CI_DIR", raising=False)
    monkeypatch.delenv("LEAF_READSET_DIR", raising=False)
    monkeypatch.setenv("PYTHONPATH", "existing-python-path")
    for suite in g.build_suites():
        # Panels now always gets a reporting wrapper (covered separately).
        # This drill isolates the unchanged read-audit command/environment seam.
        command = (list(suite.argv) if suite.id in g._STUDIO_PANELS_SUITES else
                   g.reporting_command(suite, list(suite.argv),
                                       g.suite_trace_env(suite, tmp_path, 1)))
        trace_env = g.suite_trace_env(suite, tmp_path, 1)
        before = {**g.clean_env(), **trace_env}
        assert suite.read_audit_dir is None
        assert g.read_audit_command(suite, command, trace_env, 1) is command
        assert command == suite.argv
        assert {**g.clean_env(), **trace_env} == before
    assert not list(tmp_path.iterdir())


def test_read_audit_flag_injects_pytest_environment_and_plugin(tmp_path, monkeypatch):
    g = _load_runner()
    suite = g.Suite("audit.stub", "audit stub", "pytest", tmp_path,
                    g._py_pytest("test_stub.py"), 1)
    captured = []

    def child(command, **kwargs):
        captured.append((command, kwargs["env"]))
        return SimpleNamespace(returncode=0, stdout="1 passed in 0.01s\n", stderr="")

    monkeypatch.setenv("PYTHONPATH", "existing-python-path")
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    monkeypatch.delenv("LEAF_TRUSTED_CI_DIR", raising=False)
    monkeypatch.setattr(g, "build_suites", lambda: [suite])
    monkeypatch.setattr(g, "migrate_gate_database", lambda _suites: None)
    monkeypatch.setattr(g, "record_attempt", lambda *_args: None)
    monkeypatch.setattr(g.subprocess, "run", child)
    monkeypatch.setattr(sys, "argv", ["run-all-gates.py", "--read-audit", str(tmp_path / "audit"),
                                    "--log-dir", str(tmp_path / "logs"), "--retry", "0"])
    assert g.main() == 0
    command, env = captured[0]
    output = tmp_path / "audit" / "audit%2Estub" / "1"
    assert output.is_dir()
    assert command == suite.argv + ["-p", "read_audit", "--durations=0", "--durations-min=0"]
    assert env["LEAF_READ_AUDIT_DIR"] == str(output)
    assert env["LEAF_READ_AUDIT_ROOT"] == str(g.REPO)
    assert env["PYTHONPATH"] == str(SCRIPTS / "ci") + os.pathsep + "existing-python-path"
    assert "LEAF_READ_AUDIT_DIR" not in os.environ


@pytest.mark.parametrize("kind,argv,reason", [
    ("pytest", [sys.executable, "-I", "-m", "pytest", "test_stub.py"], "isolated launcher (-I)"),
    ("pytest", [sys.executable, "opaque_launcher.py"], "pytest token missing"),
    ("vitest", ["npx", "vitest", "run"], "not pytest"),
])
def test_read_audit_unsupported_suites_run_unchanged(tmp_path, monkeypatch, kind, argv, reason):
    g = _load_runner()
    suite = g.Suite("unsupported", "unsupported", kind, tmp_path, argv, 1,
                    read_audit_dir=tmp_path / "audit")
    captured = []
    expected_env = g.clean_env()

    def child(command, **kwargs):
        captured.append((command, kwargs["env"]))
        return SimpleNamespace(returncode=0, stdout="1 passed\nTests  1 passed (1)\n", stderr="")

    monkeypatch.setattr(g.subprocess, "run", child)
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    for attempt in (1, 2):
        result = g.run_suite(suite, tmp_path, attempt=attempt, reporting_disabled=True)
        assert result.status == "PASS"
    timing_argv = argv + (["--durations=0", "--durations-min=0"]
                          if kind == "pytest" and "pytest" in argv else [])
    assert captured == [(timing_argv, expected_env), (timing_argv, expected_env)]
    rows = [json.loads(line) for line in (tmp_path / "audit/unaudited.jsonl").read_text().splitlines()]
    assert rows == [{"suite_id": suite.id, "reason": reason}]
    assert not (tmp_path / "audit" / suite.id).exists()


@pytest.mark.parametrize("deferred", [False, True])
def test_read_audit_records_database_skips(tmp_path, monkeypatch, deferred):
    g = _load_runner()
    suite = g.Suite("database", "database", "pytest", tmp_path, g._py_pytest("test_db.py"), 1,
                    db_gated=True, db_deferred="follow-up" if deferred else "",
                    read_audit_dir=tmp_path / "audit")
    monkeypatch.delenv("LEAF_GATE_REQUIRE_DATABASE", raising=False)
    monkeypatch.setattr(g, "probe_platform_db", lambda: (False, "offline", ""))
    monkeypatch.setattr(g.subprocess, "run", lambda *_a, **_k: pytest.fail("skipped suite spawned"))
    assert g.run_suite(suite, tmp_path).status == "SKIP"
    row = json.loads((tmp_path / "audit/unaudited.jsonl").read_text())
    assert row["suite_id"] == suite.id
    assert "DB unreachable" in row["reason"] or "database proof deferred" in row["reason"]


def test_read_audit_attempt_paths_and_reporting_pythonpath(tmp_path):
    g = _load_runner()
    suite = g.Suite("suite/with.dot", "stub", "pytest", tmp_path, g._py_pytest("test_stub.py"), 1,
                    read_audit_dir=tmp_path / "audit")
    for attempt in (1, 2):
        env = {"PYTHONPATH": "reporting-path", "LEAF_TEST_REPORT_DIR": "reporting-output"}
        assert g.read_audit_command(suite, suite.argv, env, attempt) == suite.argv + ["-p", "read_audit"]
        assert env["PYTHONPATH"] == str(SCRIPTS / "ci") + os.pathsep + "reporting-path"
        assert env["LEAF_TEST_REPORT_DIR"] == "reporting-output"
        output = tmp_path / "audit" / "suite%2Fwith%2Edot" / str(attempt)
        assert env["LEAF_READ_AUDIT_DIR"] == str(output)
        assert output.is_dir()


@pytest.mark.parametrize("block_root", [False, True])
def test_read_audit_setup_errors_never_fail_a_suite(tmp_path, monkeypatch, block_root):
    g = _load_runner()
    directory = tmp_path / "audit"
    if block_root:
        directory.write_text("not a directory")
    else:
        directory.mkdir()
        (directory / "stub").write_text("not a directory")
    suite = g.Suite("stub", "stub", "pytest", tmp_path, g._py_pytest("test_stub.py"), 1,
                    read_audit_dir=directory)
    captured = []

    def child(command, **kwargs):
        captured.append((command, kwargs["env"]))
        return SimpleNamespace(returncode=0, stdout="1 passed\n", stderr="")

    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    expected_env = g.clean_env()
    monkeypatch.setattr(g.subprocess, "run", child)
    assert g.run_suite(suite, tmp_path, reporting_disabled=True).status == "PASS"
    assert captured == [(suite.argv + ["--durations=0", "--durations-min=0"], expected_env)]
    if not block_root:
        row = json.loads((directory / "unaudited.jsonl").read_text())
        assert row["suite_id"] == suite.id
        assert row["reason"].startswith("audit setup failed: ")


def test_read_audit_real_pytest_records_opened_file(tmp_path, monkeypatch):
    g = _load_runner()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "payload.txt").write_text("audit payload", encoding="utf-8")
    (repo / "test_input.py").write_text(
        "def test_input():\n"
        "    with open('payload.txt') as stream:\n"
        "        assert stream.read() == 'audit payload'\n", encoding="utf-8")
    logs = tmp_path / "logs"
    logs.mkdir()
    suite = g.Suite("tiny", "tiny", "pytest", repo,
                    [sys.executable, "-P", "-m", "pytest", "test_input.py", "-q", "-p", "no:cacheprovider"], 1,
                    read_audit_dir=tmp_path / "audit")
    monkeypatch.setattr(g, "REPO", repo)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    result = g.run_suite(suite, logs, reporting_disabled=True)
    assert result.status == "PASS", result.log_path.read_text()
    entries = [json.loads(line) for path in (tmp_path / "audit/tiny/1").glob("*.jsonl")
               for line in path.read_text(encoding="utf-8").splitlines()]
    assert {"k": "f", "p": "payload.txt"} in entries


@pytest.mark.parametrize("kind,output,expected,basis", [
    ("vitest", "\x1b[32m ✓ src/widget.test.ts (3 tests | 1 skipped) 1250ms\x1b[0m\n"
     " ❯ src/other.test.jsx (2 tests | 1 failed) 2.5s\n"
     " ✓ src/minute.test.mjs (1 test) 1m\n"
     " Tests  3 passed | 1 failed | 1 skipped (5)\n",
     {"src/widget.test.ts": 1.25, "src/other.test.jsx": 2.5, "src/minute.test.mjs": 60},
     "vitest reported file duration"),
    ("pytest", "================ slowest durations ================\n"
     "\x1b[33m0.25s setup tests/test_widget.py::test_widget\x1b[0m\n"
     "1.50s call tests/test_widget.py::private_title.py\n"
     "0.05s teardown tests/test_widget.py::test_widget\n"
     "0.00s call tests/test_zero.py::test_zero\n"
     "================ 2 passed in 9.00s ================\n",
     {"tests/test_widget.py": 1.8, "tests/test_zero.py": 0}, "pytest phase duration sum"),
    ("script", "Running 3 tests using 1 worker\n"
     "  \x1b[32m✓  1 [chromium] › e2e/widget.spec.mjs:12:3 › private title (250ms)\x1b[0m\n"
     "  ✘  2 [chromium] › e2e/widget.spec.mjs:24:3 › another title (1.5s)\n"
     "  ✓  3 e2e/other.spec.ts:8 › title (1m)\n"
     "  2 passed (2.0m)\n",
     {"e2e/widget.spec.mjs": 1.75, "e2e/other.spec.ts": 60}, "playwright test duration sum"),
])
def test_file_timing_real_reporter_rows(tmp_path, monkeypatch, kind, output, expected, basis):
    g = _load_runner()
    monkeypatch.setattr(g, "REPO", tmp_path)
    suite = g.Suite("timed", "timed", kind, tmp_path / "package", [], None)
    rows = g.parse_file_timings(suite, output)
    assert {row["file"]: row["seconds"] for row in rows} == pytest.approx(
        {"package/" + path: value for path, value in expected.items()})
    assert {row["basis"] for row in rows} == {basis}
    assert all(set(row) == {"file", "seconds", "basis"} for row in rows)


@pytest.mark.parametrize("kind,output", [
    ("vitest", " ✓ src/real.test.ts > misleading.test.ts (1 test) 50ms\n"
     "   ✓ title names src/secret.test.ts (1 test) 50ms\n"
     " ✓ ../../outside.test.ts (1 test) 50ms\n"
     " ✓ C:\\outside.test.ts (1 test) 50ms\n"
     " ✓ src/bad\x00.test.ts (1 test) 50ms\n"
     " ✓ src/bad\x1b]0;secret.test.ts (1 test) 50ms\n"
     " Test Files  1 passed (1)\n Duration  50ms\n"),
    ("pytest", "1.00s call tests/test_outside_section.py::test_fake\n"
     "================ slowest 10 durations ================\n"
     "0.50s call ../../test_outside.py::test_secret\n"
     "0.50s call tests/bad\x7f.py::test_secret\n"
     "0.50s unknown tests/test_unknown.py::test_unknown\n"
     "================ 1 passed in 0.50s ================\n"
     "1.00s call tests/test_outside_section.py::test_fake\n"),
    ("playwright", "  ✓  1 [chromium] › ../../outside.spec.ts:1:2 › title (1s)\n"
     "  ✓  2 [chromium] › title mentions e2e/secret.spec.ts:1:2 › title (1s)\n"
     "  1) [chromium] › e2e/failure.spec.ts:1:2 › title (1s)\n"
     "  ✓  3 [chromium] › e2e/unknown.spec.ts:1:2 › title (4h)\n"
     "  -  4 [chromium] › e2e/skipped.spec.ts:1:2 › title\n"
     "  1 passed (3.2s)\n"),
    ("tsc", "  ✓  1 e2e/fake.spec.ts:1 › title (1s)\n"),
])
def test_file_timing_ignores_unsupported_titles_and_escape_paths(tmp_path, monkeypatch, kind, output):
    g = _load_runner()
    monkeypatch.setattr(g, "REPO", tmp_path)
    suite = g.Suite("timed", "timed", kind, tmp_path / "package", [], None)
    assert g.parse_file_timings(suite, output) == []


def test_file_timing_normalizes_paths_from_suite_cwd(tmp_path, monkeypatch):
    g = _load_runner()
    monkeypatch.setattr(g, "REPO", tmp_path / "repo")
    suite = g.Suite("timed", "timed", "pytest", tmp_path, [], None)
    rows = g.parse_file_timings(suite, "======== slowest durations ========\n"
                               "0.25s setup repo\\tests\\test_real.py::test_a\n"
                               "0.75s call repo/tests/test_real.py::test_b[../../secret.py]\n")
    assert rows == [{"file": "tests/test_real.py", "seconds": 1.0,
                     "basis": "pytest phase duration sum"}]


@pytest.mark.parametrize("rc,summary,status", [(0, "2 passed", "PASS"),
                                               (1, "1 failed, 1 passed", "FAIL")])
@pytest.mark.parametrize("corpus_launcher", [False, True])
def test_file_timing_run_suite_reaches_parent_stdout_without_changing_verdict_or_selection(
        tmp_path, monkeypatch, capsys, rc, summary, status, corpus_launcher):
    g = _load_runner()
    monkeypatch.setattr(g, "REPO", tmp_path)
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k selected")
    argv = ([sys.executable, "-I", str(g.SCRIPTS_DIR / "ci/run_unprivileged_pytest.py"), "pytest"]
            if corpus_launcher else [sys.executable, "-m", "pytest"])
    argv += ["tests/test_real.py::test_selected", "-q"]
    suite = g.Suite("timed", "timed", "pytest", tmp_path, argv, 2)
    captured = []

    def child(command, **kwargs):
        captured.append((command, kwargs))
        return SimpleNamespace(returncode=rc, stdout=(
            "======== slowest durations ========\n"
            "0.25s setup tests/test_real.py::test_selected[private-title]\n"
            "0.75s call tests/test_real.py::test_selected[private-title]\n"
            f"======== {summary} in 9.00s ========\n"), stderr="")

    monkeypatch.setattr(g.subprocess, "run", child)
    monkeypatch.setattr(g, "run_capture_command", child)
    result = g.run_suite(suite, tmp_path, attempt=3, reporting_disabled=True)
    assert result.status == status
    assert result.got == "2"
    assert result.counts == g.parse_pytest(f"{summary} in 9.00s")
    assert suite.argv == argv
    command, options = captured[0]
    if corpus_launcher:
        assert command == argv
        assert options["env"]["PYTEST_ADDOPTS"] == "-k selected --durations=0 --durations-min=0"
    else:
        assert command == argv + ["--durations=0", "--durations-min=0"]
        assert options["env"]["PYTEST_ADDOPTS"] == "-k selected"
    assert options["cwd"] == str(suite.cwd)
    assert options["capture_output"] is True
    lines = capsys.readouterr().out.splitlines()
    rows = [json.loads(line.removeprefix("LEAF_FILE_TIMING ")) for line in lines
            if line.startswith("LEAF_FILE_TIMING ")]
    assert rows == [{"schema": "leaf.ci.file-timing.v1", "suite_id": "timed", "attempt": 3,
                     "file": "tests/test_real.py", "seconds": 1.0,
                     "basis": "pytest phase duration sum"}]
    assert "private-title" not in "\n".join(lines)


def test_file_timing_parser_failure_cannot_change_verdict(tmp_path, monkeypatch, capsys):
    g = _load_runner()
    suite = g.Suite("timed", "timed", "vitest", tmp_path, ["npx", "vitest", "run"], 1)
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    monkeypatch.setattr(g.subprocess, "run", lambda *_a, **_k: SimpleNamespace(
        returncode=0, stdout="Tests  1 passed (1)\n", stderr=""))

    def broken_parser(*_args):
        raise ValueError("private failure text")

    monkeypatch.setattr(g, "parse_file_timings", broken_parser)
    result = g.run_suite(suite, tmp_path, reporting_disabled=True)
    assert result.status == "PASS"
    assert result.got == "1"
    assert "LEAF_FILE_TIMING" not in capsys.readouterr().out


def _public_phase_row(g, **changes):
    return {"schema": "leaf.ci.playwright-phase.v1",
            "file": "web/e2e/campaign-panel.spec.mjs", "line": 3, "column": 1,
            "worker_index": 0, "retry": 0, "repeat_index": 0, "status": "passed",
            "duration_ms": 100, "setup_ms": 10, "teardown_ms": 20, "api_ms": 40,
            "reported_navigation_api_ms": 25, "unattributed_ms": 30,
            "truncated": False, "basis": g.PW_PHASE_BASIS, **changes}


def _phase_text(row):
    return "LEAF_PW_PHASE " + json.dumps(row) + "\n"


def test_panels_phase_parser_sanitizes_and_bounds():
    g = _load_runner()
    suite = g.Suite("web-studio-panels-proof", "panels", "script", REPO / "web", [], None)
    row = _public_phase_row(g)
    secret = {**row, "title": "SECRET_SENTINEL", "error": {"url": "SECRET_SENTINEL"}}
    assert g.parse_pw_phases(suite, _phase_text(secret)) == [row]
    for file in g.PW_PHASE_FILES:
        valid = {**row, "file": file}
        assert g.parse_pw_phases(suite, _phase_text(valid)) == [valid]
    for status in ("passed", "failed", "timedOut", "skipped", "interrupted", "unknown"):
        valid = {**row, "status": status, "truncated": True}
        assert g.parse_pw_phases(suite, _phase_text(valid)) == [valid]
    bad = [{"schema": "other"}, {"basis": "other"}, {"status": "SECRET_SENTINEL"},
           {"file": "web/e2e/../campaign-panel.spec.mjs"}, {"file": []},
           {"truncated": 1}, {"duration_ms": 100.006},
           {"reported_navigation_api_ms": 40.001}]
    for key in g.PW_PHASE_IDENTITIES:
        bad.extend({key: value} for value in (True, -1, 0.5, float("inf"), "0"))
    for key in g.PW_PHASE_DURATIONS:
        bad.extend({key: value} for value in (True, -1, float("nan"), float("inf"), "0"))
    for changes in bad:
        assert g.parse_pw_phases(suite, _phase_text({**row, **changes})) == []
    for key in row:
        missing = dict(row)
        del missing[key]
        assert g.parse_pw_phases(suite, _phase_text(missing)) == []
    assert g.parse_pw_phases(suite, "LEAF_PW_PHASE {broken}\nLEAF_PW_PHASE []\n") == []
    nested = "LEAF_PW_PHASE " + "[" * 1500 + "0" + "]" * 1500 + "\n"
    assert g.parse_pw_phases(suite, nested + _phase_text(row)) == [row]
    assert g.parse_pw_phases(suite, _phase_text({**row, "extra": "x" * g.PW_PHASE_MAX_LINE})) == []
    assert len(g.parse_pw_phases(suite, _phase_text(row) * (g.PW_PHASE_MAX_ROWS + 10))) == g.PW_PHASE_MAX_ROWS
    other = g.Suite("other", "other", "script", suite.cwd, [], None)
    assert g.parse_pw_phases(other, _phase_text(row)) == []
    assert g.parse_pw_phases(suite, _phase_text({**row, "duration_ms": 100.004}))
    # Line timings are inclusive; their sum may exceed the aggregate API time.
    with_lines = {**row, "api_lines": [{"line": 7, "api_ms": 40},
                                      {"line": 8, "api_ms": 30}], "api_lines_omitted": 2}
    private_lines = {**with_lines, "api_lines": [
        {**item, "title": "SECRET_SENTINEL", "url": "SECRET_SENTINEL",
         "location": {"file": "SECRET_SENTINEL"}} for item in with_lines["api_lines"]]}
    assert g.parse_pw_phases(suite, _phase_text(private_lines)) == [with_lines]
    for lines in ([], [{"line": i + 1, "api_ms": 0} for i in range(16)],
                  [{"line": 9007199254740991, "api_ms": 40.004}]):
        valid = {**row, "api_lines": lines, "api_lines_omitted": 0}
        assert g.parse_pw_phases(suite, _phase_text(valid)) == [valid]
    bad_lines = [None, {}, "SECRET_SENTINEL", [None], [[]],
                 [{"line": 1}], [{"api_ms": 1}],
                 [{"line": 1, "api_ms": 1}] * 2,
                 [{"line": i + 1, "api_ms": 1} for i in range(17)]]
    bad_lines.extend([{"line": value, "api_ms": 1}] for value in
                     (True, 0, -1, 1.5, "1", float("inf"), 9007199254740992))
    bad_lines.extend([{"line": 1, "api_ms": value}] for value in
                     (True, -1, "1", float("nan"), float("inf"), 40.006))
    for lines in bad_lines:
        assert g.parse_pw_phases(suite, _phase_text({**with_lines, "api_lines": lines})) == []
    for omitted in (True, -1, 0.5, "0", None, float("nan"), float("inf"), 10 ** 400):
        assert g.parse_pw_phases(suite, _phase_text({**with_lines, "api_lines_omitted": omitted})) == []


@pytest.mark.parametrize("failure", [None, "parser", "stdout"])
@pytest.mark.parametrize("rc,status", [(0, "PASS"), (1, "FAIL")])
def test_panels_phase_run_suite_stdout_and_failures(tmp_path, monkeypatch, capsys, failure, rc, status):
    g = _load_runner()
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    suite = g.Suite("web-studio-panels-proof", "panels", "script", tmp_path,
                    ["npx", "playwright", "test", "--workers=3"], None)
    row = _public_phase_row(g)
    monkeypatch.setattr(g.subprocess, "run", lambda *_a, **_k: SimpleNamespace(
        returncode=rc, stdout=_phase_text({**row, "title": "SECRET_SENTINEL"}) + "1 passed (1s)\n",
        stderr=""))
    def broken(*_a, **_k):
        raise ValueError("SECRET_SENTINEL")
    if failure == "parser":
        monkeypatch.setattr(g, "parse_pw_phases", broken)
    elif failure == "stdout":
        def print_row(text, **_kwargs):
            if text.startswith("LEAF_PW_PHASE "):
                raise OSError("SECRET_SENTINEL")
        monkeypatch.setattr(g, "print", print_row, raising=False)
    result = g.run_suite(suite, tmp_path, attempt=2, reporting_disabled=True)
    assert result.status == status
    output = capsys.readouterr().out
    assert "SECRET_SENTINEL" not in output
    rows = [json.loads(line[len("LEAF_PW_PHASE "):]) for line in output.splitlines()
            if line.startswith("LEAF_PW_PHASE ")]
    assert rows == ([{**row, "suite_id": suite.id, "attempt": 2}] if failure is None else [])


@pytest.mark.parametrize("trusted", [False, True])
def test_panels_phase_wrapper_preserves_config_and_other_suites(tmp_path, monkeypatch, trusted):
    g = _load_runner()
    monkeypatch.delenv("LEAF_TRUSTED_CI_DIR", raising=False)
    monkeypatch.setattr(g, "process_capture_enabled", lambda: False)
    if trusted:
        monkeypatch.setenv("LEAF_TRUSTED_CI_DIR", str(tmp_path / "trusted"))
    phase = str((g.WEB / "e2e/panelsTimingReporter.mjs").resolve())
    config = tmp_path / "fixture.mjs"
    config.write_text("export default {testDir: './e2e', outputDir: './results', "
                      "reporter: [['list'], ['html', {outputFolder: './report'}], ["
                      + json.dumps(phase) + "]], webServer: {command: 'serve'}, "
                      "projects: [{testDir: './project'}]};", encoding="utf-8")
    argv = ["npx", "--no-install", "playwright", "test", "--config", config.name,
            "e2e/campaign-panel.spec.mjs", "--workers=3"]
    suite = g.Suite("web-studio-panels-proof", "panels", "script", tmp_path, argv, None)
    command = g.reporting_command(suite, argv, {"LEAF_TEST_REPORT_DIR": str(tmp_path / "out")})
    assert suite.argv == argv
    index = argv.index("--config") + 1
    assert command[:index] == argv[:index] and command[index + 1:] == argv[index + 1:]
    node = shutil.which("node")
    assert node is not None, "Node is required for the panels phase drill"
    script = ("import assert from 'node:assert/strict'; import config from "
              + json.dumps(Path(command[index]).as_uri()) + ";\n"
              + "assert.deepEqual(config.reporter.slice(0, 2), [['list'], ['html', {outputFolder: "
              + json.dumps(str(tmp_path / "report")) + "}]]);\n"
              + "assert.equal(config.reporter.filter(r => r[0] === " + json.dumps(phase) + ").length, 1);\n"
              + "assert.equal(config.reporter.length, " + str(4 if trusted else 3) + ");\n"
              + ("assert.equal(config.reporter[3][0], "
                 + json.dumps(str(tmp_path / "trusted/playwright-leaf.mjs")) + ");\n" if trusted else "")
              + "assert.equal(config.webServer.cwd, " + json.dumps(str(tmp_path)) + ");\n"
              + "assert.equal(config.testDir, " + json.dumps(str(tmp_path / "e2e")) + ");\n"
              + "assert.equal(config.outputDir, " + json.dumps(str(tmp_path / "results")) + ");\n"
              + "assert.equal(config.projects[0].testDir, " + json.dumps(str(tmp_path / "project")) + ");\n")
    proc = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True,
                          text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    for option in (["--reporter=list," + phase], ["--reporter", "list," + phase]):
        cli = g.reporting_command(suite, ["npx", "playwright", "test", *option],
                                  {"LEAF_TEST_REPORT_DIR": str(tmp_path / "cli")})
        assert cli[-1].split("=", 1)[1].split(",").count(phase) == 1
    other = g.Suite("other", "other", "script", tmp_path, argv, None)
    other_command = g.reporting_command(other, argv, {"LEAF_TEST_REPORT_DIR": str(tmp_path / "other")})
    if trusted:
        text = Path(other_command[index]).read_text(encoding="utf-8")
        assert "panelsTimingReporter" not in text
        assert "playwright-leaf.mjs" in text
    else:
        assert other_command == argv
        assert not (tmp_path / "other").exists()


def test_panels_next_strict_mode_suite_and_phase_matrix():
    node = shutil.which("node")
    assert node is not None, "Node is required for the panels Next config drill"
    config = (REPO / "web/next.config.mjs").as_uri()
    script = "import nextConfig from " + json.dumps(config) + ";\n" + r"""
import assert from 'node:assert/strict';
const keys = ['LEAF_READSET_SUITE', 'LEAF_NEXT_DEV_INSTANCE'];
const saved = keys.map(key => process.env[key]);
const setEnv = (key, value) => {
  if (value === undefined) delete process.env[key];
  else process.env[key] = value;
};
try {
  const panels = 'web-studio-panels-proof';
  const panels2 = 'web-studio-panels-proof-2';
  const panelSuites = new Set([panels, panels2]);
  const suites = [undefined, '', panels, panels2, 'web-studio-editor-proof',
    'web-studio-panels', panels + '-extra', 'prefix-' + panels,
    panels.toUpperCase(), panels + ' ', ' ' + panels];
  const phases = [undefined, 'phase-development-server', 'phase-production-build',
    'phase-production-server', 'phase-export', 'phase-export-outdir',
    'phase-test', 'phase-info', 'phase-development-server-extra'];
  for (const instance of [undefined, 'panels-proof']) {
    setEnv('LEAF_NEXT_DEV_INSTANCE', instance);
    for (const suite of suites) {
      setEnv('LEAF_READSET_SUITE', suite);
      for (const phase of phases) {
        const config = nextConfig(phase);
        const development = phase === 'phase-development-server';
        const label = JSON.stringify({suite, phase, instance});
        assert.equal(config.reactStrictMode, !(development && panelSuites.has(suite)), label);
        assert.equal(Object.hasOwn(config, 'output'), !development, label);
        assert.equal(config.output, development ? undefined : 'export', label);
        assert.equal(Object.hasOwn(config, 'distDir'), development && !!instance, label);
        assert.equal(config.distDir,
          development && instance ? `.next-dev-${instance}` : undefined, label);
        assert.equal(typeof config.rewrites, development ? 'function' : 'undefined', label);
        assert.deepEqual(config.images, {unoptimized: true}, label);
        assert.equal(config.poweredByHeader, false, label);
        assert.equal(typeof config.webpack, 'function', label);
      }
    }
  }
} finally {
  keys.forEach((key, index) => setEnv(key, saved[index]));
}
"""
    proc = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True,
                          text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr


def test_panels_phase_reporter_public_event_drill():
    node = shutil.which("node")
    assert node is not None, "Node is required for the panels phase drill"
    reporter = (REPO / "web/e2e/panelsTimingReporter.mjs").as_uri()
    script = "import Reporter from " + json.dumps(reporter) + ";\n" + r"""
import assert from 'node:assert/strict';
const secret = 'SECRET_SENTINEL';
let output = '';
const write = process.stdout.write;
process.stdout.write = text => { output += text; return true; };
try {
  const reporter = new Reporter();
  const test = {location: {file: '/repo/web/e2e/campaign-panel.spec.mjs', line: 4, column: 2},
    repeatEachIndex: 1, title: secret};
  const result = (extra = {}) => ({startTime: new Date(1000), duration: 100,
    workerIndex: 2, retry: 0, status: 'passed', errors: [secret], ...extra});
  const a = result(), b = result({retry: 1});
  reporter.onTestBegin(test, a);
  reporter.onTestBegin(test, b);
  const step = (r, start, duration, title = secret, category = 'pw:api', parent, location) => {
    const s = {startTime: new Date(start), duration, title, category, parent, location};
    reporter.onStepEnd(test, r, s);
    return s;
  };
  const before = {title: 'Before Hooks', category: 'hook', startTime: new Date(990), duration: 30};
  const nested = {title: 'Before Hooks', category: 'hook', parent: before};
  step(a, 1000, 90, secret, 'pw:api', nested);
  reporter.onStepEnd(test, a, nested);
  reporter.onStepEnd(test, a, before);
  step(a, 1080, 50, 'After Hooks', 'hook');
  step(a, 1010, 30, 'page.goto(' + secret + ')');
  step(a, 1030, 40);
  step(a, 1060, 30, 'frame.reload ' + secret);
  step(b, 1000, 10, 'page.goto ' + secret);
  reporter.onTestEnd(test, a);
  reporter.onTestEnd(test, a); // Duplicate finish must not emit or recreate state.
  reporter.onTestBegin(test, a);
  step(a, 1000, 100);
  reporter.onTestEnd(test, a);
  reporter.onTestEnd(test, b);
  const missing = result({startTime: undefined});
  reporter.onTestBegin(test, missing);
  step(missing, 1000, 100);
  reporter.onTestEnd(test, missing);
  const invalid = result();
  reporter.onTestBegin(test, invalid);
  reporter.onStepEnd(test, invalid, {category: 'pw:api', title: secret, duration: 50});
  step(invalid, NaN, 100);
  step(invalid, 1000, NaN);
  step(invalid, 1000, -1);
  reporter.onTestEnd(test, invalid);
  const invalidResult = result({startTime: new Date(NaN), duration: NaN});
  reporter.onTestEnd(test, invalidResult);
  const unsupported = {...test, location: {...test.location, file: '/repo/other.spec.mjs'}};
  const ignored = result();
  reporter.onTestBegin(unsupported, ignored);
  step(ignored, 1000, 100);
  reporter.onTestEnd(unsupported, ignored);
  const bounded = result();
  reporter.onTestBegin(test, bounded);
  for (let i = 0; i < 10001; i++) step(bounded, 1000, 1, secret, 'pw:api', undefined,
    {file: test.location.file, line: i + 1});
  reporter.onTestEnd(test, bounded);
  assert.ok(!output.includes(secret));
  const rows = output.trim().split('\n').map(line => {
    assert.ok(line.startsWith('LEAF_PW_PHASE '));
    return JSON.parse(line.slice('LEAF_PW_PHASE '.length));
  });
  assert.equal(rows.length, 6);
  assert.deepEqual(rows.map(r => [r.setup_ms, r.teardown_ms, r.api_ms,
    r.reported_navigation_api_ms, r.unattributed_ms]), [
      [20, 20, 60, 40, 0], [0, 0, 10, 10, 90], [0, 0, 0, 0, 100],
      [0, 0, 0, 0, 100], [0, 0, 0, 0, 0], [0, 0, 1, 0, 99]]);
  assert.equal(rows[0].retry, 0);
  assert.equal(rows[1].retry, 1);
  assert.equal(rows[0].repeat_index, 1);
  assert.equal(rows[5].truncated, true);
  assert.deepEqual(rows[5].api_lines, Array.from({length: 16}, (_, i) => ({line: i + 1, api_ms: 1})));
  assert.equal(rows[5].api_lines_omitted, 9984);
  for (const row of rows.slice(0, 5)) {
    assert.deepEqual(row.api_lines, []); // Absent locations cannot be inferred.
    assert.equal(row.api_lines_omitted, 0);
  }
  for (const row of rows) {
    assert.ok(Math.abs(row.duration_ms - row.setup_ms - row.teardown_ms - row.api_ms
      - row.unattributed_ms) <= 0.005);
    assert.ok(row.reported_navigation_api_ms <= row.api_ms);
    assert.ok(JSON.stringify(row).length + 'LEAF_PW_PHASE '.length < 4096);
  }
  output = '';
  const located = result();
  const location = line => ({file: test.location.file, line, column: 1, title: secret});
  const at = (r, start, duration, line, parent) => step(r, start, duration, secret,
    'pw:api', parent, location(line));
  reporter.onTestBegin(test, located);
  at(located, 1000, 90, 50, nested); // Hook descendants never become line timings.
  reporter.onStepEnd(test, located, before);
  step(located, 1080, 50, 'After Hooks', 'hook');
  const outer = at(located, 1010, 60, 10);
  at(located, 1040, 30, 10); // Same-line overlaps are unioned.
  at(located, 1030, 40, 20, outer); // Different lines remain inclusive.
  at(located, 990, 40, 30);
  at(located, 1070, 200, 40);
  step(located, 1040, 5, secret, 'pw:api', undefined,
    {file: String.raw`\repo\web\e2e\sub\..\campaign-panel.spec.mjs`, line: 60});
  for (const loc of [undefined, {}, {file: test.location.file},
    {file: '/foreign/web/e2e/campaign-panel.spec.mjs', line: 70},
    {file: '/repo/web/e2e/recovery-controls.spec.mjs', line: 71},
    ...[true, 0, -1, 1.5, '1', NaN, Infinity, Number.MAX_SAFE_INTEGER + 1].map(location)]) {
    step(located, 1040, 5, secret, 'pw:api', undefined, loc);
  }
  reporter.onTestEnd(test, located);
  const ranked = result();
  reporter.onTestBegin(test, ranked);
  for (let line = 1; line <= 20; line++) at(ranked, 1000, line, line);
  at(ranked, 1000, 0, 100);
  at(ranked, 1100, 10, 101);
  reporter.onTestEnd(test, ranked);
  const clipped = result();
  reporter.onTestBegin(test, clipped);
  at(clipped, 990, 40, 1);
  at(clipped, 1080, 50, 2);
  step(clipped, 1040, 10, secret, 'test.step', undefined, location(3));
  reporter.onTestEnd(test, clipped);
  assert.ok(!output.includes(secret));
  const lineRows = output.trim().split('\n').map(line => {
    assert.ok(line.length < 4096);
    return JSON.parse(line.slice('LEAF_PW_PHASE '.length));
  });
  assert.equal(lineRows.length, 3);
  assert.deepEqual(lineRows[0].api_lines, [
    {line: 10, api_ms: 50}, {line: 20, api_ms: 40},
    {line: 30, api_ms: 10}, {line: 40, api_ms: 10}, {line: 60, api_ms: 5}]);
  assert.equal(lineRows[0].api_lines_omitted, 0);
  assert.deepEqual([lineRows[0].setup_ms, lineRows[0].teardown_ms, lineRows[0].api_ms,
    lineRows[0].unattributed_ms], [20, 20, 60, 0]);
  assert.ok(lineRows[0].api_lines.reduce((sum, item) => sum + item.api_ms, 0) > lineRows[0].api_ms);
  assert.deepEqual(lineRows[1].api_lines,
    Array.from({length: 16}, (_, i) => ({line: 20 - i, api_ms: 20 - i})));
  assert.equal(lineRows[1].api_lines_omitted, 4);
  assert.deepEqual(lineRows[2].api_lines, [{line: 1, api_ms: 30}, {line: 2, api_ms: 20}]);
  assert.equal(lineRows[2].api_lines_omitted, 0);
  for (const row of lineRows) {
    assert.ok(Math.abs(row.duration_ms - row.setup_ms - row.teardown_ms - row.api_ms
      - row.unattributed_ms) <= 0.005);
    for (const item of row.api_lines) {
      assert.deepEqual(Object.keys(item).sort(), ['api_ms', 'line']);
      assert.ok(item.api_ms >= 0 && item.api_ms <= row.api_ms);
    }
  }
} finally { process.stdout.write = write; }
"""
    proc = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True,
                          text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""


def _failed_log_retention_helper():
    spec = importlib.util.spec_from_file_location(
        "retain_failed_gate_logs", SCRIPTS / "ci/retain_failed_gate_logs.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _unprivileged_helper():
    spec = importlib.util.spec_from_file_location(
        "run_unprivileged_pytest", SCRIPTS / "ci/run_unprivileged_pytest.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_unprivileged_named_gates_preserve_contract(monkeypatch, tmp_path):
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    for sid, target, floor, gated in (
        ("server-lab-runs", "tests/test_lab_runs.py", 24, False),
        ("server-lab-corpus-executor", "tests/test_lab_corpus_executor.py", 14, True),
        ("server-project-drawing-write", "tests/test_project_drawing_write.py", 9, True),
        ("server-project-string-tags", "tests/test_project_string_tags.py", 48, True),
    ):
        # The launcher must accept every target the registry routes through it (job 18101).
        launched = runner._py_pytest(target)[2:]
        assert _unprivileged_helper().validate_args(launched) == launched
        suite = suites[sid]
        expected_argv = ([sys.executable, "-I", str(SCRIPTS / "ci/run_unprivileged_pytest.py"),
                          *runner._py_pytest(target)[2:]] if sys.platform.startswith("linux")
                         else runner._py_pytest(target))
        assert suite.argv == expected_argv
        assert suite.cwd == runner.SERVER
        assert suite.uses_database and suite.db_gated == gated
        assert suite.expected == floor
        monkeypatch.setenv("LEAF_TRUSTED_CI_DIR", str(SCRIPTS / "ci"))
        monkeypatch.setenv("LEAF_READSET_DIR", str(tmp_path / "readsets"))
        env = runner.suite_trace_env(suite, tmp_path, 1)
        command = runner.reporting_command(suite, suite.argv, env)
        assert command[:len(suite.argv)] == suite.argv
        assert command[len(suite.argv):len(suite.argv) + 2] == ["-p", "pytest_selection"]
        assert "--leaf-output=" + env["LEAF_TEST_REPORT_DIR"] in command
        assert json.loads((Path(env["LEAF_TEST_REPORT_DIR"]) / "report-only.json").read_text())["apply_filter"] is False


@pytest.mark.parametrize("args", [[], ["sh", "-c", "id"], ["pytest", "tests/test_other.py"],
    ["pytest", "tests/test_lab_runs.py", "--override-ini=pythonpath=/private"],
    ["pytest", "tests/test_lab_runs.py", "-p", "arbitrary_plugin"],
    ["pytest", "tests/test_lab_runs.py", "../tests/test_lab_runs.py"]])
def test_unprivileged_refuses_other_commands(args):
    with pytest.raises(ValueError):
        _unprivileged_helper().validate_args(args)


def test_unprivileged_nodeids_and_normal_options():
    helper = _unprivileged_helper()
    args = ["pytest", "tests/test_lab_runs.py::test_one", "tests/test_lab_runs.py::test_two",
            "-q", "--color=no", "-r", "s", "-p", "no:cacheprovider"]
    assert helper.validate_args(args) == args


def test_unprivileged_source_snapshot_excludes_untracked_and_preserves_bytes(tmp_path, monkeypatch):
    helper = _unprivileged_helper()
    repo = tmp_path / "original"
    repo.mkdir(mode=0o700)
    paths = ["server/tests/test_lab_runs.py", "engine/pinned.tar.gz", "deploy/gen_seccomp_filter.c",
             "scripts/proof_project_pg.py", "platform/module.py", "scripts/ci/run_unprivileged_pytest.py"]
    before = {}
    for name in paths:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"exact\x00bytes\xff")
        path.chmod(0o600)
        before[name] = (path.read_bytes(), path.stat().st_mode)
    (repo / "secret-untracked").write_text("private")
    monkeypatch.setattr(helper.subprocess, "run", lambda *a, **k: SimpleNamespace(
        stdout=b"\0".join(name.encode() for name in paths[:-1]) + b"\0"))
    copied = tmp_path / "snapshot"
    helper.snapshot(repo, copied, helper.Budget())
    assert not (copied / "secret-untracked").exists()
    for name, (content, mode) in before.items():
        assert (copied / name).read_bytes() == content
        assert ((repo / name).read_bytes(), (repo / name).stat().st_mode) == (content, mode)


def test_unprivileged_refuses_escaping_and_symlink_sources(tmp_path):
    helper = _unprivileged_helper()
    for name in ("../outside", "/etc/passwd", ".git/config", "bad\\path"):
        with pytest.raises(ValueError):
            helper.safe_file(tmp_path, name)
    if sys.platform.startswith("linux"):
        (tmp_path / "link").symlink_to("/etc/passwd")
        with pytest.raises(ValueError, match="symlink"):
            helper.safe_file(tmp_path, "link")
        (tmp_path / "directory").symlink_to("/etc", target_is_directory=True)
        with pytest.raises(ValueError, match="symlink"):
            helper.safe_file(tmp_path, "directory/passwd")


@pytest.mark.parametrize("limit", ["MAX_FILES", "MAX_BYTES"])
def test_unprivileged_copy_budget_refuses_before_output(tmp_path, monkeypatch, limit):
    helper = _unprivileged_helper()
    original = tmp_path / "source"
    original.write_bytes(b"bounded source")
    monkeypatch.setattr(helper, limit, 0)
    with pytest.raises(ValueError, match="budget"):
        helper.Budget().copy(original, tmp_path / "destination")
    assert not (tmp_path / "destination").exists()
    assert original.read_bytes() == b"bounded source"


def test_unprivileged_handback_maps_exact_output_refs_and_refuses_redirects(tmp_path):
    helper = _unprivileged_helper()
    private, original = tmp_path / "private", tmp_path / "original"
    private.mkdir()
    (private / "capture-suites.json").write_text(json.dumps([
        {"outcomes_ref": str(private / "attempts-main.jsonl"), "test_ids": ["suite::test"]}]))
    (private / "attempts-main.jsonl").write_text('{"outcome":"failed"}\n')
    helper.handback(private, original, [(str(private), str(original))], helper.Budget())
    assert json.loads((original / "capture-suites.json").read_text())[0]["outcomes_ref"] == str(original / "attempts-main.jsonl")
    assert json.loads((original / "attempts-main.jsonl").read_text())["outcome"] == "failed"
    with pytest.raises(ValueError, match="collision"):
        helper.handback(private, original, [], helper.Budget())
    if sys.platform.startswith("linux"):
        (private / "redirect.json").symlink_to("/etc/passwd")
        with pytest.raises(ValueError):
            helper.handback(private, tmp_path / "other", [], helper.Budget())


def test_unprivileged_real_clean_child_identity_and_nnp(tmp_path):
    if not sys.platform.startswith("linux"):
        return  # No Linux identity proof is asserted on other platforms.
    helper = _unprivileged_helper()
    # Exercise the actual child boundary, replacing only the final pytest exec.
    program = (
        "import importlib.util,os; "
        f"s=importlib.util.spec_from_file_location('launcher',{str(helper.SELF)!r}); "
        "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
        "os.execv=lambda *a: None; m.child(['pytest','tests/test_lab_runs.py'])"
    )
    command = [sys.executable, "-I", "-c", program]
    if os.geteuid() == 0:
        # Copy only this helper into a traversable private directory for UID10003.
        with helper.tempfile.TemporaryDirectory(prefix="leaf-identity-", dir="/tmp") as raw:
            directory = Path(raw)
            copied = directory / "launcher.py"
            copied.write_bytes(helper.SELF.read_bytes())
            copied.chmod(0o600)
            helper.own_tree(directory)
            command[-1] = program.replace(repr(str(helper.SELF)), repr(str(copied)))
            command = [shutil.which("setpriv") or "/usr/bin/setpriv", "--reuid=10003", "--regid=10003",
                       "--clear-groups", "--bounding-set=-all", "--inh-caps=-all", "--ambient-caps=-all", *command]
            result = subprocess.run(command, capture_output=True, text=True, cwd="/tmp", timeout=15)
    else:
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert "CapEff=0 CapPrm=0 CapInh=0 CapAmb=0 NNP=1" in result.stdout
    assert "uid=0 " not in result.stdout
    assert f"uid={10003 if os.geteuid() == 0 else os.geteuid()} " in result.stdout


def test_unprivileged_rejects_privileged_identity(monkeypatch):
    helper = _unprivileged_helper()
    monkeypatch.setattr(helper.Path, "read_text", lambda self: (
        "Uid:\t0 0 0 0\nCapEff:\t0\nCapPrm:\t0\nCapInh:\t0\nCapAmb:\t0\nNoNewPrivs:\t1\n"))
    with pytest.raises(ValueError, match="identity"):
        helper.identity()


@pytest.mark.parametrize("field,value", [("CapEff", "1"), ("CapPrm", "1"),
    ("CapInh", "1"), ("CapAmb", "1"), ("NoNewPrivs", "0")])
def test_unprivileged_rejects_each_unclean_identity_field(monkeypatch, field, value):
    helper = _unprivileged_helper()
    fields = dict(Uid="10003 10003 10003 10003", CapEff="0", CapPrm="0", CapInh="0", CapAmb="0", NoNewPrivs="1")
    fields[field] = value
    monkeypatch.setattr(helper.Path, "read_text", lambda self: "\n".join(k + ": " + v for k, v in fields.items()))
    with pytest.raises(ValueError, match="identity"):
        helper.identity()


def test_unprivileged_private_runtime_bytes_and_declared_readset_destination(tmp_path, monkeypatch):
    helper = _unprivileged_helper()
    trusted = tmp_path / "trusted"
    trusted.mkdir(mode=0o700)
    names = ("sitecustomize.py", "pytest_selection.py", "select_tests.py", "trace_reads.py")
    for name in names:
        (trusted / name).write_bytes(b"# frozen trusted bytes\n")
        (trusted / name).chmod(0o600)
    (trusted / "unrelated-secret").write_text("must not be copied")
    private = tmp_path / "private"
    private.mkdir()
    monkeypatch.setattr(helper, "snapshot", lambda repo, dest, budget: dest.mkdir())
    monkeypatch.setattr(helper, "own_tree", lambda directory: None)
    env = {"LEAF_TRUSTED_CI_DIR": str(trusted), "PYTHONPATH": str(trusted),
           "LEAF_READSET_DIR": str(tmp_path / "readsets"), "LEAF_READSET_SUITE": "suite/a.b",
           "LEAF_READSET_ATTEMPT": "2", "DATABASE_URL": "private-dsn"}
    source, args, child_env, outputs, mappings = helper.prepare(
        private, ["pytest", "tests/test_lab_runs.py"], env)
    copied = Path(child_env["LEAF_TRUSTED_CI_DIR"])
    assert child_env["PYTHONPATH"] == str(copied)
    assert sorted(p.name for p in copied.iterdir()) == sorted(names)
    assert all((copied / name).read_bytes() == (trusted / name).read_bytes() for name in names)
    assert outputs == [(Path(child_env["LEAF_READSET_DIR"]) / "suite%2Fa%2Eb/2",
                        tmp_path / "readsets/suite%2Fa%2Eb/2")]
    assert child_env["DATABASE_URL"] == "private-dsn"
    assert "private-dsn" not in repr(args)
    assert env["PYTHONPATH"] == str(trusted)


def test_unprivileged_prepare_failure_cleans_private_tree_and_sanitizes(tmp_path, monkeypatch, capsys):
    if not sys.platform.startswith("linux") or os.geteuid() != 0:
        return
    helper = _unprivileged_helper()
    seen = []
    def fail(directory, args, environment):
        seen.append(directory)
        (directory / "partial").write_text("private")
        raise ValueError("private exception and DATABASE_URL")
    monkeypatch.setattr(helper, "prepare", fail)
    assert helper.main(["pytest", "tests/test_lab_runs.py"]) == 125
    assert seen and not seen[0].exists()
    output = capsys.readouterr()
    assert output.err == "corpus launcher refused stage=prepare class=ValueError\n"


def test_unprivileged_supervisor_reaps_detached_descendant_and_propagates_exit(tmp_path):
    if not sys.platform.startswith("linux"):
        return
    helper = _unprivileged_helper()
    pidfile = tmp_path / "pid"
    program = (
        "import os,time; pid=os.fork(); "
        f"open({str(pidfile)!r},'w').write(str(pid)) if pid else None; "
        "os._exit(9) if pid else None; os.setsid(); time.sleep(60)"
    )
    assert helper.supervise([sys.executable, "-I", "-c", program], tmp_path, os.environ.copy()) == 9
    pid = int(pidfile.read_text())
    assert not Path(f"/proc/{pid}").exists()


def test_unprivileged_supervisor_reaps_exited_orphan_before_main_child_finishes(tmp_path):
    if not sys.platform.startswith("linux"):
        return
    helper = _unprivileged_helper()
    pidfile = tmp_path / "orphan-pid"
    program = f"""
import os, pathlib, time
pidfile = pathlib.Path({str(pidfile)!r})
parent = os.fork()
if parent == 0:
    orphan = os.fork()
    if orphan:
        os._exit(0)
    os.setsid()
    pidfile.write_text(str(os.getpid()))
    time.sleep(0.15)
    os._exit(0)
os.waitpid(parent, 0)
deadline = time.monotonic() + 3
while not pidfile.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
while pidfile.exists() and pathlib.Path('/proc/' + pidfile.read_text()).exists() and time.monotonic() < deadline:
    time.sleep(0.01)
os._exit(7 if pidfile.exists() and not pathlib.Path('/proc/' + pidfile.read_text()).exists() else 8)
"""
    assert helper.supervise([sys.executable, "-I", "-c", program], tmp_path, os.environ.copy()) == 7


def test_unprivileged_supervisor_forwards_termination(tmp_path):
    if not sys.platform.startswith("linux"):
        return
    helper = _unprivileged_helper()
    pidfile = tmp_path / "child-pid"
    child_code = f"import os,time; open({str(pidfile)!r},'w').write(str(os.getpid())); time.sleep(60)"
    program = (
        "import importlib.util,os,sys; "
        f"s=importlib.util.spec_from_file_location('launcher',{str(helper.SELF)!r}); "
        "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
        f"sys.exit(m.supervise([sys.executable,'-I','-c',{child_code!r}],{str(tmp_path)!r},os.environ.copy()))"
    )
    process = subprocess.Popen([sys.executable, "-I", "-c", program])
    try:
        deadline = time.monotonic() + 10
        while not (pidfile.exists() and pidfile.read_text()) and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pidfile.exists()
        process.terminate()
        assert process.wait(timeout=10) == 143
        assert not Path("/proc/" + pidfile.read_text()).exists()
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()


def test_unprivileged_real_root_private_inputs_reports_cleanup_and_exit(tmp_path, monkeypatch):
    if not sys.platform.startswith("linux") or os.geteuid() != 0:
        return  # Root-start proof must be supplied by the root Linux verifier.
    helper = _unprivileged_helper()
    repo = tmp_path / "repo"
    (repo / "server").mkdir(parents=True, mode=0o700)
    launcher = repo / "scripts/ci/run_unprivileged_pytest.py"
    launcher.parent.mkdir(parents=True)
    launcher.write_bytes(helper.SELF.read_bytes())
    # A tiny pytest module discriminates the launcher boundary without replaying suites.
    probe = repo / "server/pytest.py"
    probe.write_text(
        "import json,os,sys\nfrom pathlib import Path\n"
        "opts=dict(a.split('=',1) for a in sys.argv if a.startswith('--leaf-'))\n"
        "assert json.loads(Path(opts['--leaf-selection']).read_text()) == {'apply_filter':False}\n"
        "assert Path(os.environ['HOME']).stat().st_uid == os.getuid() != 0\n"
        "assert Path(os.environ['TMPDIR']).stat().st_uid == os.getuid()\n"
        "out=Path(opts['--leaf-output'])\n"
        "(out/'completion-main.json').write_text(json.dumps({'outcomes_ref':str(out/'attempts-main.jsonl'),'source':str(Path.cwd().parent),'home':os.environ['HOME']}))\n"
        "(out/'attempts-main.jsonl').write_text('{\"outcome\":\"failed\"}\\n')\n"
        "sys.exit(7)\n")
    probe.chmod(0o600)
    report = tmp_path / "reports"
    report.mkdir(mode=0o700)
    selection = report / "report-only.json"
    selection.write_text('{"apply_filter":false}')
    monkeypatch.setattr(helper, "REPO", repo)
    actual_run = helper.subprocess.run
    def tracked(command, **kwargs):
        if command[0] == "git":
            return SimpleNamespace(stdout=b"server/pytest.py\0scripts/ci/run_unprivileged_pytest.py\0")
        return actual_run(command, **kwargs)
    monkeypatch.setattr(helper.subprocess, "run", tracked)
    for key in ("PYTHONPATH", "LEAF_TRUSTED_CI_DIR", "LEAF_READSET_DIR", "LEAF_READSET_ROOT", "LEAF_PROCESS_CAPTURE_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LEAF_TEST_REPORT_DIR", str(report))
    before = (probe.read_bytes(), probe.stat().st_mode, repo.stat().st_mode)
    code = helper.main(["pytest", "tests/test_lab_runs.py", "--leaf-output=" + str(report),
                        "--leaf-selection=" + str(selection), "--leaf-repo=" + str(repo)])
    assert code == 7
    evidence = json.loads((report / "completion-main.json").read_text())
    assert evidence["source"] == str(repo)
    assert evidence["outcomes_ref"] == str(report / "attempts-main.jsonl")
    assert not Path(evidence["home"]).parent.exists()
    assert (probe.read_bytes(), probe.stat().st_mode, repo.stat().st_mode) == before
    assert json.loads(selection.read_text()) == {"apply_filter": False}


def _failed_log_retention_inputs(tmp_path, rows):
    result = tmp_path / "result.json"
    result.write_text(json.dumps({"results": rows}), encoding="utf-8")
    logs = tmp_path / "logs"
    logs.mkdir()
    return result, logs, tmp_path / "retained"


def test_failed_log_retention_fail_only_retry_identity(tmp_path):
    import hashlib
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [
        {"id": "green", "status": "PASS", "attempts": 2},
        {"id": "red", "status": "FAIL", "attempts": 3,
         "test_report": {"path": str(tmp_path / "outside-secret")}}])
    for name, content in [("green.log", b"passing"), ("red.log", b"first stack"),
                          ("red.retry1.log", b"middle"), ("red.retry2.log", b"last stack")]:
        (logs / name).write_bytes(content)
    manifest = helper.retain_failed_logs(result, logs, output)
    assert [e["source"] for e in manifest["files"]] == ["red.retry2.log", "red.log"]
    assert set(p.name for p in output.iterdir()) == {"red.retry2.log", "red.log", "manifest.json"}
    for entry in manifest["files"]:
        content = (logs / entry["source"]).read_bytes()
        assert (output / entry["copy"]).read_bytes() == content
        assert entry["source_sha256"] == entry["copy_sha256"] == hashlib.sha256(content).hexdigest()
        assert entry["original_size"] == entry["copied_size"] == len(content)
        assert entry["truncated"] is False
    assert json.loads((output / "manifest.json").read_text()) == manifest


def test_failed_log_retention_identical_original(tmp_path):
    helper = _failed_log_retention_helper()
    args = _failed_log_retention_inputs(tmp_path, [{"id": "red", "status": "FAIL", "attempts": 2}])
    for name in ("red.log", "red.retry1.log"):
        (args[1] / name).write_bytes(b"same stack")
    manifest = helper.retain_failed_logs(*args)
    assert manifest["copied_files"] == 1
    assert manifest["files"][1]["status"] == "identical_to_latest"


def test_failed_log_retention_missing_and_cli_diagnostics(tmp_path, capsys):
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [{"id": "red", "status": "FAIL"}])
    assert helper.main(["--result", str(result), "--logs", str(logs), "--output", str(output)]) == 0
    assert '"missing": 1' in capsys.readouterr().out
    assert json.loads((output / "manifest.json").read_text())["files"][0]["status"] == "missing"
    result.write_text("secret invalid JSON", encoding="utf-8")
    assert helper.main(["--result", str(result), "--logs", str(logs), "--output", str(tmp_path / "bad")]) == 1
    assert "secret" not in capsys.readouterr().out
    assert not (tmp_path / "bad").exists()
    result.unlink()
    with pytest.raises(OSError):
        helper.retain_failed_logs(result, logs, tmp_path / "missing")
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("suite", ["../outside", "/outside", "a/b", "a\\b", "..", "x" * 129])
def test_failed_log_retention_unsafe_ids(tmp_path, suite):
    helper = _failed_log_retention_helper()
    args = _failed_log_retention_inputs(tmp_path, [{"id": suite, "status": "FAIL"}])
    with pytest.raises(ValueError, match="unsafe_suite_id"):
        helper.retain_failed_logs(*args)
    assert not args[2].exists()


def test_failed_log_retention_symlinks_no_external_access(tmp_path, monkeypatch):
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [{"id": "red", "status": "FAIL"}])
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret"
    secret.write_bytes(b"never open me")
    try:
        (logs / "red.log").symlink_to(secret)
        output.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable")
    real_open = helper.os.open
    def guarded_open(path, flags, *args, **kwargs):
        assert str(path) != str(secret)
        assert str(path) != str(outside)
        return real_open(path, flags, *args, **kwargs)
    monkeypatch.setattr(helper.os, "open", guarded_open)
    with pytest.raises(ValueError, match="output_collision"):
        helper.retain_failed_logs(result, logs, output)
    assert set(p.name for p in outside.iterdir()) == {"secret"}
    output.unlink()
    manifest = helper.retain_failed_logs(result, logs, output)
    assert manifest["files"][0]["status"] == "rejected"
    assert manifest["copied_files"] == 0
    assert secret.read_bytes() == b"never open me"


@pytest.mark.parametrize("kind", ["result", "logs", "output-parent"])
def test_failed_log_retention_symlink_path_components(tmp_path, kind):
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [{"id": "red", "status": "FAIL"}])
    link = tmp_path / "link"
    try:
        link.symlink_to(tmp_path, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable")
    args = {"result_path": result, "log_dir": logs, "output_dir": output}
    args[{"result": "result_path", "logs": "log_dir", "output-parent": "output_dir"}[kind]] = (
        link / {"result": "result.json", "logs": "logs", "output-parent": "retained"}[kind])
    with pytest.raises(ValueError, match="unsafe_path"):
        helper.retain_failed_logs(**args)
    assert not output.exists()


def test_failed_log_retention_special_files(tmp_path):
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [
        {"id": "directory", "status": "FAIL"}, {"id": "pipe", "status": "FAIL"}])
    (logs / "directory.log").mkdir()
    if hasattr(os, "mkfifo"):
        os.mkfifo(logs / "pipe.log")
    else:
        (logs / "pipe.log").mkdir()
    manifest = helper.retain_failed_logs(result, logs, output)
    assert [entry["status"] for entry in manifest["files"]] == ["rejected", "rejected"]
    assert manifest["copied_files"] == 0


def test_failed_log_retention_tail_and_total_budget(tmp_path):
    import hashlib
    helper = _failed_log_retention_helper()
    rows = [{"id": f"red{i}", "status": "FAIL", "attempts": 2} for i in range(10)]
    result, logs, output = _failed_log_retention_inputs(tmp_path, rows)
    contents = b"discard head\n" * 30000 + b"ACTIONABLE FINAL STACK\n"
    for row in rows:
        (logs / (row["id"] + ".retry1.log")).write_bytes(contents)
        (logs / (row["id"] + ".log")).write_bytes(b"original")
    manifest = helper.retain_failed_logs(result, logs, output)
    assert manifest["copied_bytes"] == helper.TOTAL_LIMIT
    assert manifest["copied_files"] == 8
    for entry in manifest["files"][:8]:
        copied = (output / entry["copy"]).read_bytes()
        assert copied == contents[-helper.FILE_LIMIT:]
        assert entry["truncated"] and entry["original_size"] == len(contents)
        assert entry["source_sha256"] == hashlib.sha256(contents).hexdigest()
        assert entry["copy_sha256"] == hashlib.sha256(copied).hexdigest()
    assert all(entry["status"] == "budget_exhausted" and entry["truncated"]
               for entry in manifest["files"][8:])


@pytest.mark.parametrize("oversized", [False, True])
def test_failed_log_retention_window_without_marker(tmp_path, monkeypatch, oversized):
    import hashlib
    helper = _failed_log_retention_helper()
    monkeypatch.setattr(helper, "FILE_LIMIT", 4096)
    result, logs, output = _failed_log_retention_inputs(tmp_path, [{"id": "red", "status": "FAIL"}])
    # Marker-like text inside a line must not select a failure window.
    content = b"prefix FAIL: not a marker\n" * (400 if oversized else 4) + b"final summary\n"
    (logs / "red.log").write_bytes(content)
    manifest = helper.retain_failed_logs(result, logs, output)
    copied = (output / "red.log").read_bytes()
    assert copied == content[-helper.FILE_LIMIT:]
    entry = manifest["files"][0]
    assert entry["truncated"] is oversized
    assert entry["source_sha256"] == hashlib.sha256(content).hexdigest()
    assert entry["copy_sha256"] == hashlib.sha256(copied).hexdigest()


@pytest.mark.parametrize("marker", [
    b"================ FAILURES ================\n",
    b"================ ERRORS ================\n",
    b"FAIL: test_x\n",
    b"ERROR: test_x\n",
    b"Traceback (most recent call last):\n",
])
def test_failed_log_retention_failure_window(tmp_path, monkeypatch, marker):
    import hashlib
    helper = _failed_log_retention_helper()
    monkeypatch.setattr(helper, "FILE_LIMIT", 4096)
    result, logs, output = _failed_log_retention_inputs(tmp_path, [{"id": "red", "status": "FAIL"}])
    content = (b"setup output\n" * 400 + marker
               + b"Traceback (most recent call last):\nAssertionError: Roles confirmed\n"
               + b"0.00s call test_x\n" * 3000 + b"1 failed, 3000 passed\n")
    (logs / "red.log").write_bytes(content)
    manifest = helper.retain_failed_logs(result, logs, output)
    copied = (output / "red.log").read_bytes()
    assert copied.startswith(marker)
    assert b"AssertionError: Roles confirmed\n" in copied
    assert b"\n[device CI: middle of log omitted]\n" in copied
    assert copied.endswith(b"1 failed, 3000 passed\n")
    assert len(copied) <= helper.FILE_LIMIT
    assert manifest["files"][0]["truncated"] is True
    assert manifest["files"][0]["source_sha256"] == hashlib.sha256(content).hexdigest()


@pytest.mark.parametrize("limit", [16 * 1024, 64 * 1024])
def test_failed_log_retention_guarantees_head_after_marker_with_long_line(tmp_path, monkeypatch, limit):
    helper = _failed_log_retention_helper()
    monkeypatch.setattr(helper, "FILE_LIMIT", limit)
    result, logs, output = _failed_log_retention_inputs(tmp_path, [{"id": "red", "status": "FAIL"}])
    marker = b"================ FAILURES ================\n"
    failure = (marker + b"x" * (100 * 1024) + b"\n____ test_x ____\n"
               + b"E   AssertionError: boom\n"
               + b"0.84s call tests/test_x.py::test_error_path\n" * 3000
               + b"1 failed\n")
    (logs / "red.log").write_bytes(b"setup output\n" * 100 + failure)
    helper.retain_failed_logs(result, logs, output)
    copied = (output / "red.log").read_bytes()
    head, notice, tail = copied.partition(b"\n[device CI: middle of log omitted]\n")
    head_budget = limit - min(32 * 1024, limit // 4) - len(notice)
    assert notice
    assert head == failure[:head_budget]
    assert head.startswith(marker)
    assert len(head) >= min(32 * 1024, head_budget)
    assert tail.endswith(b"1 failed\n")
    assert len(copied) <= limit


@pytest.mark.parametrize("newline_offset", [32 * 1024 - 1, 32 * 1024, 32 * 1024 + 1])
def test_failed_log_retention_head_newline_guarantee_boundary(tmp_path, monkeypatch, newline_offset):
    helper = _failed_log_retention_helper()
    limit = 64 * 1024
    monkeypatch.setattr(helper, "FILE_LIMIT", limit)
    result, logs, output = _failed_log_retention_inputs(tmp_path, [{"id": "red", "status": "FAIL"}])
    marker = b"================ FAILURES ================\n"
    failure = (marker + b"x" * (newline_offset - len(marker)) + b"\n"
               + b"y" * (100 * 1024) + b"\n"
               + b"0.84s call tests/test_x.py::test_error_path\n" * 3000)
    (logs / "red.log").write_bytes(failure)
    helper.retain_failed_logs(result, logs, output)
    copied = (output / "red.log").read_bytes()
    head, notice, tail = copied.partition(b"\n[device CI: middle of log omitted]\n")
    assert notice
    head_budget = limit - min(32 * 1024, limit // 4) - len(notice)
    # Trimming is allowed only at or beyond the guaranteed window.
    expected_length = newline_offset + 1 if newline_offset >= 32 * 1024 else head_budget
    assert head == failure[:expected_length]
    assert tail.startswith(b"0.84s call ")
    assert len(copied) <= limit


def test_failed_log_retention_default_limit_keeps_traceback_after_long_line(tmp_path):
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [{"id": "red", "status": "FAIL"}])
    marker = b"================ FAILURES ================\n"
    traceback = b"____ test_x ____\nE   AssertionError: boom\n"
    failure = (marker + b"x" * (100 * 1024) + b"\n" + traceback
               + b"0.84s call tests/test_x.py::test_error_path\n" * 10000)
    (logs / "red.log").write_bytes(b"setup output\n" * 100 + failure)
    helper.retain_failed_logs(result, logs, output)
    copied = (output / "red.log").read_bytes()
    head, notice, tail = copied.partition(b"\n[device CI: middle of log omitted]\n")
    assert notice
    assert head.startswith(failure[:32 * 1024])
    assert traceback in head
    assert tail.startswith(b"0.84s call ")
    assert len(copied) <= helper.FILE_LIMIT


@pytest.mark.parametrize("marker", [
    b"================ FAILURES ================\n",
    b"FAIL: test_x\n",
    b"Traceback (most recent call last):\n",
    b"=" * 65536 + b" ERRORS =\n",
])
def test_failed_log_retention_marker_crosses_digest_chunk(tmp_path, monkeypatch, marker):
    helper = _failed_log_retention_helper()
    monkeypatch.setattr(helper, "FILE_LIMIT", 8192)
    result, logs, output = _failed_log_retention_inputs(tmp_path, [{"id": "red", "status": "FAIL"}])
    content = (b"x" * (65536 - 5) + b"\n" + marker + b"AssertionError: boundary\n"
               + b"0.00s call test_x\n" * 1000 + b"1 failed\n")
    (logs / "red.log").write_bytes(content)
    helper.retain_failed_logs(result, logs, output)
    copied = (output / "red.log").read_bytes()
    if len(marker) < helper.FILE_LIMIT:
        assert copied.startswith(marker)
        assert b"AssertionError: boundary\n" in copied
    else:
        # An unbounded banner must still be detected with bounded scanner memory.
        # The guaranteed head now keeps banner bytes even without a newline.
        assert copied.startswith(b"=" * 1024)
        assert b"\n[device CI: middle of log omitted]\n" in copied
    assert copied.endswith(b"1 failed\n")
    assert len(copied) <= helper.FILE_LIMIT


def test_failed_log_retention_window_tail_drops_partial_line(tmp_path, monkeypatch):
    helper = _failed_log_retention_helper()
    monkeypatch.setattr(helper, "FILE_LIMIT", 4096)
    result, logs, output = _failed_log_retention_inputs(tmp_path, [{"id": "red", "status": "FAIL"}])
    content = (b"setup\n" * 1000 + b"FAIL: test_x\nAssertionError: failure\n"
               + b"timing row\n" * 1000 + b"credential=" + b"s" * 1500
               + b"\ncomplete final line\n")
    (logs / "red.log").write_bytes(content)
    helper.retain_failed_logs(result, logs, output)
    copied = (output / "red.log").read_bytes()
    head, notice, tail = copied.partition(b"\n[device CI: middle of log omitted]\n")
    assert notice
    # The guaranteed head may end mid-line; only the tail must be line-aligned.
    assert head.startswith(b"FAIL: test_x\nAssertionError: failure\n")
    assert tail == b"complete final line\n"
    assert len(copied) <= helper.FILE_LIMIT


def test_failed_log_retention_window_overlapping_tail(tmp_path, monkeypatch):
    helper = _failed_log_retention_helper()
    monkeypatch.setattr(helper, "FILE_LIMIT", 4096)
    result, logs, output = _failed_log_retention_inputs(tmp_path, [{"id": "red", "status": "FAIL"}])
    failure = b"FAIL: test_x\nAssertionError: failure\n" + b"timing row\n" * 100 + b"1 failed\n"
    (logs / "red.log").write_bytes(b"setup\n" * 1000 + failure)
    helper.retain_failed_logs(result, logs, output)
    assert (output / "red.log").read_bytes() == failure


def test_failed_log_retention_count_cap_and_result_cap(tmp_path):
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [
        {"id": f"red{i}", "status": "FAIL"} for i in range(130)])
    for i in range(130):
        (logs / f"red{i}.log").write_bytes(b"stack")
    manifest = helper.retain_failed_logs(result, logs, output)
    assert manifest["copied_files"] == 128 and len(manifest["files"]) == 128
    assert manifest["omitted_candidates"] == 2
    result.write_bytes(b" " * (helper.RESULT_LIMIT + 1))
    with pytest.raises(ValueError, match="result_too_large"):
        helper.retain_failed_logs(result, logs, tmp_path / "oversize")
    assert not (tmp_path / "oversize").exists()


def test_failed_log_retention_no_fail_and_collision(tmp_path):
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [
        {"id": "green", "status": "PASS"}, {"id": "skip", "status": "SKIP"}])
    (logs / "green.log").write_bytes(b"passing logs must not compete")
    manifest = helper.retain_failed_logs(result, logs, output)
    assert manifest["files"] == [] and manifest["copied_bytes"] == manifest["copied_files"] == 0
    assert [p.name for p in output.iterdir()] == ["manifest.json"]
    original = (output / "manifest.json").read_bytes()
    with pytest.raises(ValueError, match="output_collision"):
        helper.retain_failed_logs(result, logs, output)
    assert (output / "manifest.json").read_bytes() == original
    assert (logs / "green.log").read_bytes() == b"passing logs must not compete"


def test_failed_log_retention_no_fail_needs_no_logs(tmp_path):
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [])
    logs.rmdir()
    manifest = helper.retain_failed_logs(result, logs, output)
    assert manifest["files"] == [] and manifest["copied_files"] == 0
    assert not logs.exists()


@pytest.mark.parametrize("payload", [{}, {"results": {}}, {"results": [None]},
                                    {"results": [{"id": "red", "status": "FAIL", "attempts": True}]}])
def test_failed_log_retention_malformed_shapes(tmp_path, payload):
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [])
    result.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError):
        helper.retain_failed_logs(result, logs, output)
    assert not output.exists()


def test_failed_log_retention_result_symlink_no_read(tmp_path):
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [])
    outside = tmp_path / "outside-result"
    outside.write_bytes(b"secret malformed result must never be parsed")
    result.unlink()
    try:
        result.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable")
    with pytest.raises((OSError, ValueError)) as caught:
        helper.retain_failed_logs(result, logs, output)
    assert "malformed_result" not in str(caught.value)
    assert not output.exists()
    assert outside.read_bytes() == b"secret malformed result must never be parsed"


def test_failed_log_stdout_shell_advisory_order_and_verdict():
    source = (REPO / ".codebuild/ci.sh").read_text(encoding="utf-8")
    gate = source.index('python scripts/run-all-gates.py --jobs', source.index('# LEAF_DIAGNOSTIC_END'))
    assert source.rindex('export PYTHONUNBUFFERED=1', 0, gate) < gate
    capture = source.index('python -I -B scripts/ci/retain_failed_gate_logs.py', gate)
    next_step = source.index('if [[ "$postgres_status" != 0 && "$gate_status" == 0 ]]', gate)
    block = source[capture:next_step]
    assert gate < capture < next_step
    assert '|| gate_status=$?' in source[gate:capture]
    assert '--result /tmp/gate-results/gate-result.json --logs /tmp/gate-logs --output /tmp/gate-results/failed-gate-logs' in block
    assert "|| echo 'WARNING: failed gate log retention unavailable' >&2" in block
    assert "gate_status=" not in block and 'if ' not in block
    assert '--emit-stdout --source "$HEAD_SHA" --build-id "${CODEBUILD_BUILD_ID:-}"' in block
    assert source.count('--emit-stdout --source "$HEAD_SHA" --build-id "${CODEBUILD_BUILD_ID:-}"') == 2
    assert 'tail -c 16384 "/tmp/gate-logs/' not in source
    assert 'lines = log_path.read_text' not in source
    assert '--body /tmp/gate-results/gate-result.json' in source
    assert source.rstrip().endswith('exit "$gate_status"')
    assert subprocess.run([_load_runner()._bash(), '-n', str(REPO / '.codebuild/ci.sh')], capture_output=True).returncode == 0


def _failed_stdout_frames(text):
    chunks, manifests = [], []
    for line in text.splitlines():
        if line.startswith('LEAF_FAILED_LOG_CHUNK '):
            chunks.append(json.loads(line.split(' ', 1)[1]))
        elif line.startswith('LEAF_FAILED_LOG_MANIFEST '):
            manifests.append(json.loads(line.split(' ', 1)[1]))
    return chunks, manifests


def test_failed_log_stdout_playwright_original_retry_and_digests(tmp_path, capsys):
    import hashlib
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [
        {'id': 'browser-proof', 'status': 'FAIL', 'attempts': 2},
        {'id': 'green', 'status': 'PASS'}])
    case = '1) [chromium] > tests/project.spec.ts:42 > preserves project after reopen'
    locator = "Locator: getByRole('button', { name: 'Reopen project', exact: true })"
    block = case + '\nError: expect(locator).toBeVisible() failed\n' + locator + '\nExpected: visible\nReceived: hidden\n'
    originals = {'browser-proof.log': block + 'Original attempt\n',
                 'browser-proof.retry1.log': block + 'Retry attempt\n'}
    for name, text in originals.items():
        (logs / name).write_text(text, encoding='utf-8')
    (logs / 'green.log').write_text('green content must not publish')
    source, build = 'a' * 40, 'leaf-ci-test:' + '1' * 32
    assert helper.main(['--result', str(result), '--logs', str(logs), '--output', str(output),
                        '--emit-stdout', '--source', source, '--build-id', build]) == 0
    printed = capsys.readouterr().out
    chunks, manifests = _failed_stdout_frames(printed)
    assert len(manifests) == 1 and len(manifests[0]['files']) == 2
    assert 'green content' not in printed
    for name, text in originals.items():
        body = ''.join(c['text'] for c in chunks if c['log_name'] == name)
        assert case in body and locator in body and body == text
        entry = next(e for e in manifests[0]['files'] if e['source'] == name)
        digest = hashlib.sha256(text.encode()).hexdigest()
        assert entry['source_sha256'] == entry['copy_sha256'] == digest
        assert entry['redacted_sha256'] == entry['published_sha256'] == digest
        assert entry['published_bytes'] == len(text.encode())
        assert not entry['publication_truncated']
    assert all(c['source_sha'] == source and c['build_id'] == build for c in chunks)


@pytest.mark.parametrize('shape', ['header', 'assignment', 'dsn', 'uri', 'signed', 'encoded_signed',
                                  'relative_signed', 'encoded_relative_signed', 'environment',
                                  'nested_context', 'unfinished_context', 'private_key'])
def test_failed_log_stdout_secret_shapes_never_publish(tmp_path, shape):
    import hashlib
    import io
    helper = _failed_log_retention_helper()
    secret = 'unit' + '-private-value-never-publish'
    if shape == 'header':
        raw = ': '.join(('Authorization', ' '.join(('Bearer', secret))))
    elif shape == 'assignment':
        raw = json.dumps({'client_secret': secret})
    elif shape == 'dsn':
        raw = 'postgresql' + '://reader:' + secret + '@db.invalid/scratch'
    elif shape == 'uri':
        raw = 'https' + '://reader:' + secret + '@service.invalid/resource'
    elif shape in ('signed', 'encoded_signed'):
        key = 'X-Amz-Signature' if shape == 'signed' else '%58-Amz-Signature'
        raw = 'https://files.invalid/input?' + key + '=' + secret + '&safe=value'
    elif shape in ('relative_signed', 'encoded_relative_signed'):
        key = 'X-Amz-Signature' if shape == 'relative_signed' else '%58-Amz-Signature'
        raw = 'GET /input?' + key + '=' + secret + '&safe=value'
    elif shape == 'environment':
        raw = 'UNRECOGNIZED_SETTING=' + secret
    elif shape == 'nested_context':
        raw = 'context = {\n"member": {"display": "' + secret + '"}\n}\nLocator: safe button'
    elif shape == 'unfinished_context':
        raw = 'context = {\n"member": {"display": "' + secret + '"}'
    else:
        raw = '-' * 5 + 'BEGIN' + ' PRIVATE KEY' + '-' * 5 + '\n' + secret + '\n' + '-' * 5 + 'END' + ' PRIVATE KEY' + '-' * 5
    result, logs, output = _failed_log_retention_inputs(tmp_path, [{'id': 'red', 'status': 'FAIL'}])
    content = ('Exact failing case\n' + raw + '\n').encode()
    (logs / 'red.log').write_bytes(content)
    manifest = helper.retain_failed_logs(result, logs, output)
    stream = io.StringIO()
    published = helper.emit_failed_logs(manifest, output, 'a' * 40, 'leaf-ci-test:' + '1' * 32, stream)
    assert secret not in stream.getvalue()
    chunks, _ = _failed_stdout_frames(stream.getvalue())
    body = ''.join(c['text'] for c in chunks)
    assert 'Exact failing case' in body and 'REDACTED' in body
    assert published['files'][0]['source_sha256'] == hashlib.sha256(content).hexdigest()
    assert published['files'][0]['redacted_sha256'] == hashlib.sha256(body.encode()).hexdigest()
    assert published['files'][0]['redacted_sha256'] != published['files'][0]['source_sha256']
    assert (output / 'red.log').read_bytes() == content


def test_failed_log_stdout_green_needs_no_identity_or_log_read(tmp_path, capsys):
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [{'id': 'green', 'status': 'PASS'}])
    (logs / 'green.log').write_text('private green diagnostic')
    assert helper.main(['--result', str(result), '--logs', str(logs), '--output', str(output), '--emit-stdout']) == 0
    printed = capsys.readouterr().out
    assert 'LEAF_FAILED_LOG_' not in printed and 'private green diagnostic' not in printed


@pytest.mark.parametrize('change', ['symlink', 'modified', 'oversize', 'traversal'])
def test_failed_log_stdout_refuses_changed_or_unsafe_copies(tmp_path, change):
    import io
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [{'id': 'red', 'status': 'FAIL'}])
    (logs / 'red.log').write_text('known case')
    manifest = helper.retain_failed_logs(result, logs, output)
    outside = tmp_path / 'outside'
    outside.write_text('outside content must never publish')
    if change == 'symlink':
        (output / 'red.log').unlink()
        (output / 'red.log').symlink_to(outside)
    elif change == 'modified':
        (output / 'red.log').write_text('modified content must never publish')
    elif change == 'oversize':
        (output / 'red.log').write_bytes(b'x' * (helper.FILE_LIMIT + 1))
    else:
        manifest['files'][0]['copy'] = '../outside'
    stream = io.StringIO()
    if change == 'traversal':
        with pytest.raises(ValueError, match='unsafe_publication_copy'):
            helper.emit_failed_logs(manifest, output, 'a' * 40, 'leaf-ci-test:' + '1' * 32, stream)
        assert stream.getvalue() == ''
    else:
        public = helper.emit_failed_logs(manifest, output, 'a' * 40, 'leaf-ci-test:' + '1' * 32, stream)
        assert public['files'][0]['publication_status'] == 'copy_refused'
        assert not _failed_stdout_frames(stream.getvalue())[0]
    assert 'content must never publish' not in stream.getvalue()


def test_failed_log_stdout_tail_drops_partial_line_and_wire_is_bounded(tmp_path, monkeypatch):
    import hashlib
    import io
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [{'id': 'red', 'status': 'FAIL'}])
    monkeypatch.setattr(helper, 'FILE_LIMIT', 80)
    (logs / 'red.log').write_text('unlabelled-private-fragment' * 20 + '\nExact failing case\nLocator: visible button\n')
    manifest = helper.retain_failed_logs(result, logs, output)
    stream = io.StringIO()
    public = helper.emit_failed_logs(manifest, output, 'a' * 40, 'leaf-ci-test:' + '1' * 32, stream)
    chunks, _ = _failed_stdout_frames(stream.getvalue())
    body = ''.join(c['text'] for c in chunks)
    assert body == 'Exact failing case\nLocator: visible button\n'
    assert public['files'][0]['partial_first_line_dropped']
    assert public['files'][0]['published_sha256'] == hashlib.sha256(body.encode()).hexdigest()
    assert len(stream.getvalue().encode()) <= helper.STDOUT_LIMIT


def test_failed_log_stdout_wire_budget_caps_escaped_text(tmp_path):
    import io
    helper = _failed_log_retention_helper()
    rows = [{'id': 'red' + str(i), 'status': 'FAIL'} for i in range(8)]
    result, logs, output = _failed_log_retention_inputs(tmp_path, rows)
    for row in rows:
        (logs / (row['id'] + '.log')).write_bytes(b'"\\\n' * (helper.FILE_LIMIT // 3))
    manifest = helper.retain_failed_logs(result, logs, output)
    stream = io.StringIO()
    public = helper.emit_failed_logs(manifest, output, 'a' * 40, 'leaf-ci-test:' + '1' * 32, stream)
    assert len(stream.getvalue().encode()) <= helper.STDOUT_LIMIT
    assert any(e['publication_truncated'] for e in public['files'])


def test_failed_log_stdout_invalid_identity_is_not_echoed(tmp_path, capsys):
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [{'id': 'red', 'status': 'FAIL'}])
    (logs / 'red.log').write_text('failure')
    private = 'unit-private-identity'
    assert helper.main(['--result', str(result), '--logs', str(logs), '--output', str(output),
                        '--emit-stdout', '--source', 'a' * 40, '--build-id', private]) == 1
    assert private not in capsys.readouterr().out


def test_prod_readonly_contract_gate_registration():
    runner = _load_runner()
    suites = [s for s in runner.build_suites() if s.id == "web-prod-readonly-contract"]
    assert len(suites) == 1
    suite = suites[0]
    assert suite.cwd == runner.WEB
    assert suite.argv[-2:] == ["run", "check:prod-readonly-contract"]
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    assert suite.id in selection["mandatory_suite_ids"]


def test_pp3a_gate_registration():
    runner = _load_runner()
    catalog = runner.build_suites()
    suite_ids = [s.id for s in catalog]
    suites = [s for s in catalog if s.id == "scripts-proof-project"]
    assert len(suites) == 1
    assert suite_ids.index("scripts-proof-project") == suite_ids.index("scripts-proof-project-pg") + 1
    suite = suites[0]
    assert suite.cwd == SCRIPTS
    assert suite.argv == runner._py_pytest("test_proof_project.py")
    assert suite.label == "scripts test_proof_project.py"
    assert suite.kind == "pytest" and suite.expected == 376
    assert not suite.db_gated and not suite.uses_database and not suite.opt_in_env
    assert suite.allowed_skip_reasons == suite.database_skip_reasons == ()
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    assert selection["mandatory_suite_ids"].count(suite.id) == 1
    mandatory = selection["mandatory_suite_ids"]
    assert mandatory.index(suite.id) == mandatory.index("scripts-proof-project-pg") + 1


def test_pp2_gate_registration():
    runner = _load_runner()
    suites = [s for s in runner.build_suites() if s.id == "scripts-proof-project-pg"]
    assert len(suites) == 1
    suite = suites[0]
    assert suite.cwd == SCRIPTS
    assert suite.argv == runner._py_pytest("test_proof_project_pg.py")
    assert suite.label == "scripts test_proof_project_pg.py"
    assert suite.kind == "pytest" and suite.expected == 89  # Measured 2026-10-13: PP-2d isolation, any-case names. A1/C1: +28 fake native rows and +7 C1 rows. A1d +2. A1e +2
    assert not suite.db_gated and not suite.uses_database and not suite.opt_in_env
    assert suite.allowed_skip_reasons == suite.database_skip_reasons == ()
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    assert selection["mandatory_suite_ids"].count(suite.id) == 1


def test_sip_r2_gate_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    for suite_id, folder, floor, gated in (
        ("platform-sip-r2-publication", "platform", 17, True),
        ("server-sip-r2-publication", "server", 10, False),
    ):
        suite = suites[suite_id]
        assert suite.cwd == REPO / folder
        assert suite.argv == runner._py_pytest("tests/test_sip_r2_publication.py")
        assert suite.kind == "pytest" and suite.expected == floor
        assert suite.db_gated is gated
        assert suite.allowed_skip_reasons == ()
        assert suite.database_skip_reasons == (
            (r"PostgreSQL integration test requires DATABASE_URL",) if gated else ())
        assert suite_id in selection["mandatory_suite_ids"]
    assert selection["selection_enabled"] is False


def test_sip_r1_gate_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    rows = (
        ("server-sip-r1-context", REPO / "server", "tests/test_sip_r1_context.py", 22, False),
        ("server-sip-r1-routes", REPO / "server", "tests/test_sip_r1_routes.py", 18, False),
        ("platform-sip-r1-checkout", REPO / "platform", "tests/test_sip_r1_checkout.py", 12, True),
    )
    for suite_id, cwd, target, floor, gated in rows:
        suite = suites[suite_id]
        assert suite.cwd == cwd
        assert suite.argv == runner._py_pytest(target)
        assert suite.kind == "pytest" and suite.expected == floor
        assert suite.db_gated is gated
        assert suite_id in selection["mandatory_suite_ids"]
        assert suite.allowed_skip_reasons == ((r"platform DB unreachable(?:: .+)?",) if gated else ())
    assert suites["platform-static"].expected == 267  # Source-catalog row has a dedicated owner.
    assert suites["platform"].expected == 558  # B1 transfers 647 cases to their owners.
    assert suites["gate-runner-selftest"].expected == 272  # SEL-303b mirror registration.
    assert suites["server-postgres-authority-inventory"].expected == 9
    assert suites["migration-expand-contract"].expected == 12
    assert selection["selection_enabled"] is False and selection["phase"] == "shadow"


def test_sip_r6_gate_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    for suite_id, directory, target, floor, database in (
            ("server-sip-r6-read", "server", "tests/test_sip_r6_read.py", 6, False),
            ("server-sip-r6-artifacts", "server", "tests/test_sip_r6_artifacts.py", 6, False),
            ("server-sip-r6-routes", "server", "tests/test_sip_r6_routes.py", 15, False),
            ("platform-sip-r6-outputs", "platform", "tests/test_sip_r6_outputs.py", 4, True)):
        suite = suites[suite_id]
        assert suite.id == suite_id
        assert suite.kind == "pytest" and suite.cwd == REPO / directory
        assert suite.argv == runner._py_pytest(target)
        assert suite.expected == floor
        assert suite.uses_database is database and suite.db_gated is database
        assert suite.allowed_skip_reasons == ()
        assert suite.database_skip_reasons == (
            (r"PostgreSQL integration test requires DATABASE_URL",) if database else ())
        assert selection["mandatory_suite_ids"].count(suite_id) == 1
    assert selection["selection_enabled"] is False and selection["phase"] == "shadow"


def test_sip_r5_gate_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    for suite_id, directory, target, floor, database in (
            ("server-sip-r5-policy", "server", "tests/test_sip_r5_policy.py", 15, False),
            ("server-sip-r5-routes", "server", "tests/test_sip_r5_routes.py", 18, False),
            ("platform-sip-r5-admission", "platform", "tests/test_sip_r5_admission.py", 4, True)):
        suite = suites[suite_id]
        assert suite.id == suite_id
        assert suite.kind == "pytest" and suite.cwd == REPO / directory
        assert suite.argv == runner._py_pytest(target)
        assert suite.expected == floor
        assert suite.uses_database is database and suite.db_gated is database
        assert suite.allowed_skip_reasons == ()
        assert suite.database_skip_reasons == (
            (r"PostgreSQL integration test requires DATABASE_URL",) if database else ())
        assert selection["mandatory_suite_ids"].count(suite_id) == 1
    assert selection["selection_enabled"] is False and selection["phase"] == "shadow"


def test_sip_r4_jobs_gate_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    for suite_id, directory, floor, database in (
            ("server-sip-r4-jobs", "server", 26, False),
            ("platform-sip-r4-jobs", "platform", 14, True)):
        suite = suites[suite_id]
        assert suite.id == suite_id
        assert suite.kind == "pytest" and suite.cwd == REPO / directory
        assert suite.argv == runner._py_pytest("tests/test_sip_r4_jobs.py")
        assert suite.expected == floor
        assert suite.uses_database is database and suite.db_gated is database
        assert suite.allowed_skip_reasons == ()
        assert suite.database_skip_reasons == (
            (r"PostgreSQL integration test requires DATABASE_URL",) if database else ())
        assert selection["mandatory_suite_ids"].count(suite_id) == 1
    assert selection["selection_enabled"] is False and selection["phase"] == "shadow"


def test_sip_r3b_gate_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    for suite_id, directory, floor, database in (
            ("server-sip-r3b-tools", "server", 26, True),
            ("platform-sip-r3b-tools", "platform", 7, True)):
        suite = suites[suite_id]
        assert suite.cwd == REPO / directory
        assert suite.argv == runner._py_pytest("tests/test_sip_r3b_tools.py")
        assert suite.kind == "pytest" and suite.expected == floor
        assert suite.uses_database is database and suite.db_gated is database
        assert suite.allowed_skip_reasons == ()
        assert suite.database_skip_reasons == ((r"PostgreSQL integration test requires DATABASE_URL",) if database else ())
        assert suite_id in selection["mandatory_suite_ids"]


def test_sip_r3b_chain_gate_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    for suite_id, directory, floor, database in (
            ("server-sip-r3b-chain", "server", 12, False),
            ("platform-sip-r3b-chain", "platform", 6, True)):
        suite = suites[suite_id]
        assert suite.id == suite_id
        assert suite.cwd == REPO / directory
        assert suite.argv == runner._py_pytest("tests/test_sip_r3b_chain.py")
        assert suite.kind == "pytest" and suite.expected == floor
        assert suite.uses_database is database and suite.db_gated is database
        assert suite.allowed_skip_reasons == ()
        assert suite.database_skip_reasons == ((r"PostgreSQL integration test requires DATABASE_URL",) if database else ())
        assert suite_id in selection["mandatory_suite_ids"]
    assert selection["selection_enabled"] is False and selection["phase"] == "shadow"


def test_sip_r3a_gate_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    for suite_id, directory, floor, database in (
            ("server-sip-r3a-graph", "server", 24, False),
            ("platform-sip-r3a-graph", "platform", 10, True)):
        suite = suites[suite_id]
        assert suite.cwd == REPO / directory
        assert suite.argv == runner._py_pytest("tests/test_sip_r3a_graph.py")
        assert suite.kind == "pytest" and suite.expected == floor
        assert suite.uses_database is database and suite.db_gated is database
        assert suite.allowed_skip_reasons == ()
        assert suite.database_skip_reasons == ((r"PostgreSQL integration test requires DATABASE_URL",) if database else ())
        assert suite_id in selection["mandatory_suite_ids"]


def test_sip_r4_runtime_gate_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    suite = suites["server-sip-r4-runtime"]
    assert suite.cwd == REPO / "server"
    assert suite.argv == runner._py_pytest("tests/test_sip_r4_runtime.py")
    assert suite.kind == "pytest" and suite.expected == 4
    assert suite.uses_database is False and suite.db_gated is False
    assert suite.allowed_skip_reasons == () and suite.database_skip_reasons == ()
    assert "server-sip-r4-runtime" in selection["mandatory_suite_ids"]
    assert selection["selection_enabled"] is False and selection["phase"] == "shadow"


@pytest.mark.parametrize("text, expected", [
    ("Bearer abc123", "[redacted]"),
    ("Basic dXNlcjpwYXNz", "[redacted]"),
    ("LEAF_OPS_SECRET=private-value", "LEAF_OPS_SECRET=[redacted]"),
    ('"token": "private value"', '"token": [redacted]'),
    ("Password: 'private value'", "Password: [redacted]"),
    ("AKIA1234567890ABCDEF ASIA1234567890ABCDEF", "[redacted] [redacted]"),
    ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature", "[redacted]"),
    ("https://user:pass@example.com/path", "https://[redacted]@example.com/path"),
    ("a1" * 20, "[redacted]"),
    ("\x1b[31merror\x1b[0m\x00\r\n\tend", "error\n\tend"),
    ("\x1b]0;window title\x07ordinary", "ordinary"),
    ("ordinary /tmp/test.py C:\\tmp\\test.py deadbeef 123abc",
     "ordinary /tmp/test.py C:\\tmp\\test.py deadbeef 123abc"),
    ("python: error while loading shared libraries: libpython3.12.so.1.0",
     "python: error while loading shared libraries: libpython3.12.so.1.0"),
    (None, ""),
])
def test_scrub_evidence_masks_credentials_and_preserves_diagnostics(text, expected):
    g = _load_runner()
    assert g.scrub_evidence(text) == expected


@pytest.mark.parametrize("name", [
    "key", "token", "secret", "password", "passwd", "authorization",
    "cookie", "credential", "LEAF_API_KEY", "clientToken",
])
def test_scrub_evidence_masks_each_assignment_name(name):
    g = _load_runner()
    assert g.scrub_evidence(f"{name}=private") == f"{name}=[redacted]"


def _evidence_result(g, log_path, *, status="FAIL", suite_id="studio-walk-regressions"):
    suite = g.Suite(suite_id, "Evidence suite", "script", SCRIPTS, ["python"], None)
    return g.Result(suite, status, "-", 1.0, log_path=log_path)


def test_failed_suite_evidence_prints_first_error_and_scrubbed_tail(tmp_path, capsys):
    g = _load_runner()
    log = tmp_path / "last-attempt.log"
    cause = "python: error while loading shared libraries: libpython3.12.so.1.0"
    log.write_text(f"$ python web/walk.py\n{cause}\ntoken=private\n\nlast line\n",
                   encoding="utf-8")
    result = _evidence_result(g, log)
    assert g.failed_suite_evidence([result]) == [
        "FAILED SUITE EVIDENCE: studio-walk-regressions",
        f"  first error: {cause}", "  tail:", "$ python web/walk.py",
        cause, "token=[redacted]", "last line",
    ]
    g.print_scoreboard([result], tmp_path, 1.0)
    lines = capsys.readouterr().out.splitlines()
    assert lines[-8:-1] == g.failed_suite_evidence([result])


def test_failed_suite_evidence_ignores_attempt_timestamp_and_cwd(tmp_path):
    g = _load_runner()
    logs = [tmp_path / "first.log", tmp_path / "second.log"]
    for log, timestamp, cwd in zip(
            logs, ["2026-10-02T12:00:00", "2026-10-02T12:00:01"],
            ["/tmp/failed/first-run", "/tmp/error/second-run"]):
        log.write_text(
            f"$ python test.py\n$ (cwd={cwd})\n$ attempt 1 @ {timestamp}\n"
            "error: suite failed\nlast line\n", encoding="utf-8")
    evidence = [g.failed_suite_evidence([_evidence_result(g, log)]) for log in logs]
    assert evidence[0] == evidence[1]
    assert evidence[0] == [
        "FAILED SUITE EVIDENCE: studio-walk-regressions",
        "  first error: error: suite failed", "  tail:", "$ python test.py",
        "error: suite failed", "last line",
    ]


def test_failed_suite_evidence_keeps_command_echo_in_tail(tmp_path):
    g = _load_runner()
    log = tmp_path / "command.log"
    log.write_text(
        "$ python test.py\n$ (cwd=/tmp/test-run)\n"
        "$ attempt 2 @ 2026-10-02T12:00:00\nordinary output\n",
        encoding="utf-8")
    evidence = g.failed_suite_evidence([_evidence_result(g, log)])
    assert evidence[3:] == ["$ python test.py", "ordinary output"]


def test_failed_suite_evidence_reports_no_matching_error(tmp_path):
    g = _load_runner()
    log = tmp_path / "quiet.log"
    log.write_text("$ python test.py\nordinary output\n", encoding="utf-8")
    assert "  first error: none matched" in g.failed_suite_evidence([
        _evidence_result(g, log)])


@pytest.mark.parametrize("preferred, other", [
    ("E   AssertionError: real", "FAILED tests/test_x.py::test_x\nnot ok 1 - real"),
    ("FAILED tests/test_x.py::test_x", "not ok 1 - real"),
    ("not ok 1 - real", ""),
])
def test_failed_suite_evidence_prefers_failure_lines_over_durations(tmp_path, preferred, other):
    g = _load_runner()
    log = tmp_path / "durations.log"
    log.write_text(
        "0.84s call tests/test_x.py::test_error_path\n"
        "error: earlier generic diagnostic\n" + other + "\n" + preferred + "\n",
        encoding="utf-8")
    lines = g.failed_suite_evidence([_evidence_result(g, log)])
    assert lines[1] == "  first error: " + preferred


@pytest.mark.parametrize("cause", ["Connection refused", None])
def test_failed_suite_evidence_generic_first_error_skips_durations(tmp_path, cause):
    g = _load_runner()
    log = tmp_path / "generic.log"
    log.write_text(
        "0.84s call tests/test_x.py::test_error_path\n"
        "  2s setup tests/test_x.py::test_fatal_path\n"
        "0.01s teardown tests/test_x.py::test_exception_path\n"
        + (cause + "\n" if cause else "ordinary output\n"), encoding="utf-8")
    lines = g.failed_suite_evidence([_evidence_result(g, log)])
    assert lines[1] == "  first error: " + (cause or "none matched")


@pytest.mark.parametrize("marker", ["\u2718 26", "x 26", "1)"])
def test_failed_suite_evidence_playwright_failure_beats_passing_policy_title(tmp_path, marker):
    g = _load_runner()
    log = tmp_path / "panels.log"
    failure = f"  {marker} [chromium] \u203a e2e/actual.spec.mjs:42:3 \u203a selected project"
    log.write_text(
        "  \u2713 25 e2e/recovery-controls.spec.mjs:241:3 a failed policy read (10s)\n"
        + failure + "\nError: locator.click: Test timeout of 120000ms exceeded.\n"
        + "waiting for getByRole('button', {name: 'Save'})\n"
        + "[WebServer] Circular dependency between chunks with runtime\n" * 80,
        encoding="utf-8")
    lines = g.failed_suite_evidence([_evidence_result(g, log)])
    assert lines[1] == "  first error: " + failure
    assert any("locator.click" in line for line in lines)
    assert any("getByRole" in line for line in lines)
    assert not any("[WebServer]" in line for line in lines)


def test_failed_suite_evidence_does_not_call_a_passing_policy_case_an_error(tmp_path):
    g = _load_runner()
    log = tmp_path / "passing-title.log"
    log.write_text("  \u2713 25 e2e/policy.spec.mjs:2:3 refused upload after failed read\n",
                   encoding="utf-8")
    lines = g.failed_suite_evidence([_evidence_result(g, log)])
    assert lines[1] == "  first error: none matched"


@pytest.mark.parametrize("extension", ["mjs", "ts"])
def test_failed_suite_evidence_keeps_deep_first_assertion_and_spec_frame(tmp_path, extension):
    g = _load_runner()
    log = tmp_path / "deep-playwright.log"
    failure = f"  x 1 e2e/restore.spec.{extension}:42:3 restore version"
    assertion = "Error: expect(locator).toBeVisible() token=private"
    frame = f"    at restore (/work/e2e/restore.spec.{extension}:346:7)"
    log.write_text(
        failure + "\n" + "progress\n" * 100
        + "\x1b[31m" + assertion + "\x1b[0m\n" + frame + "\n"
        + "Error: later assertion\n"
        + f"    at later (/work/e2e/later.spec.{extension}:999:1)\n"
        + "ordinary output\n" * 100, encoding="utf-8")
    lines = g.failed_suite_evidence([_evidence_result(g, log)])
    assert lines[:5] == [
        "FAILED SUITE EVIDENCE: studio-walk-regressions",
        "  first error: " + failure,
        "  assertion: Error: expect(locator).toBeVisible() token=[redacted]",
        "  spec frame: " + frame,
        "  tail:",
    ]
    assert sum("expect(locator)" in line for line in lines) == 1
    assert sum(":346:7" in line for line in lines) == 1
    assert not any("later assertion" in line or ":999:1" in line for line in lines)
    assert len("\n".join(lines)) <= 3000


def test_failed_suite_evidence_bounds_assertion_and_frame_without_repeating_first(tmp_path):
    g = _load_runner()
    log = tmp_path / "long-playwright.log"
    assertion = "Error: " + "!" * 600
    frame = "    at /work/" + "a" * 450 + ".spec.mjs:346:7"
    log.write_text("x 1 e2e/restore.spec.mjs:42:3 restore\n"
                   + assertion + "\n" + frame + "\n", encoding="utf-8")
    result = _evidence_result(g, log)
    lines = g.failed_suite_evidence([result], tail_lines=0)
    assert lines[2] == "  assertion: " + assertion[:400]
    assert lines[3] == "  spec frame: " + frame[:400]
    assert len("\n".join(g.failed_suite_evidence([result], max_chars=150))) <= 150
    log.write_text(assertion + "\n" + frame + "\n", encoding="utf-8")
    lines = g.failed_suite_evidence([result], tail_lines=0)
    assert lines[1] == "  first error: " + assertion[:400]
    assert not any(line.startswith("  assertion:") for line in lines)


def test_failed_suite_evidence_without_assertion_or_frame_is_unchanged(tmp_path):
    g = _load_runner()
    log = tmp_path / "plain.log"
    log.write_text("$ python test.py\nfailed check\nordinary output\n", encoding="utf-8")
    assert "\n".join(g.failed_suite_evidence([_evidence_result(g, log)])) == (
        "FAILED SUITE EVIDENCE: studio-walk-regressions\n"
        "  first error: failed check\n  tail:\n"
        "$ python test.py\nfailed check\nordinary output")


def test_failed_suite_evidence_retains_real_server_errors_and_scrubs_them(tmp_path):
    g = _load_runner()
    log = tmp_path / "startup.log"
    log.write_text("[WebServer] compiling\n[WebServer] Error: failed to start token=private\n",
                   encoding="utf-8")
    lines = g.failed_suite_evidence([_evidence_result(g, log)])
    assert lines[1] == "  first error: [WebServer] Error: failed to start token=[redacted]"
    assert "private" not in "\n".join(lines)


@pytest.mark.parametrize("path_kind", ["missing", "absent", "unreadable"])
def test_failed_suite_evidence_handles_unavailable_logs(tmp_path, path_kind):
    g = _load_runner()
    path = None if path_kind == "absent" else tmp_path / "missing.log"
    if path_kind == "unreadable":
        path.mkdir()
    assert g.failed_suite_evidence([_evidence_result(g, path)]) == [
        "FAILED SUITE EVIDENCE: studio-walk-regressions", "  log is unavailable",
    ]


def test_failed_suite_evidence_limits_suite_count_in_result_order():
    g = _load_runner()
    results = [_evidence_result(g, None, suite_id=f"suite-{i}") for i in range(6)]
    lines = g.failed_suite_evidence(results)
    assert [line for line in lines if line.startswith("FAILED SUITE EVIDENCE:")] == [
        *(f"FAILED SUITE EVIDENCE: suite-{i}" for i in range(5)),
        "FAILED SUITE EVIDENCE: 1 more failed suites not shown",
    ]


def test_failed_suite_evidence_reads_only_the_end_of_a_large_log(tmp_path):
    g = _load_runner()
    log = tmp_path / "large.log"
    log.write_bytes(b"fatal excluded beginning\n" + b"ordinary padding\n" * 655360 +
                    b"error retained ending\nlast line\n")
    assert log.stat().st_size > 10 * 1024 * 1024
    lines = g.failed_suite_evidence([_evidence_result(g, log)], tail_lines=2)
    assert lines == [
        "FAILED SUITE EVIDENCE: studio-walk-regressions",
        "  first error: error retained ending", "  tail:",
        "error retained ending", "last line",
    ]


def test_failed_suite_evidence_bounds_lines_tail_and_block_after_scrubbing(tmp_path):
    g = _load_runner()
    log = tmp_path / "long.log"
    log.write_text("error " + "!" * 600 + "\n" +
                   "\n".join(f"line {i} " + "!" * 600 for i in range(40)),
                   encoding="utf-8")
    result = _evidence_result(g, log)
    lines = g.failed_suite_evidence([result], max_chars=20000)
    assert len(lines[1]) == len("  first error: ") + 400
    assert len(lines[3:]) == 30
    assert lines[3].startswith("line 10 ")
    assert all(len(line) == 300 for line in lines[3:])
    assert len("\n".join(g.failed_suite_evidence([result], max_chars=150))) <= 150


@pytest.mark.parametrize("status", ["PASS", "SKIP", "UNAVAILABLE"])
def test_failed_suite_evidence_ignores_non_failed_results(status):
    g = _load_runner()
    assert g.failed_suite_evidence([_evidence_result(g, None, status=status)]) == []


def test_pass_scoreboard_existing_lines_are_unchanged(tmp_path, capsys, monkeypatch):
    g = _load_runner()
    result = _evidence_result(g, None, status="PASS")
    g.print_scoreboard([result], tmp_path, 1.0)
    actual = capsys.readouterr().out
    monkeypatch.setattr(g, "failed_suite_evidence", lambda results: [])
    g.print_scoreboard([result], tmp_path, 1.0)
    assert actual == capsys.readouterr().out
    assert "FAILED SUITE EVIDENCE:" not in actual


def test_postgres_proof_files_are_registered_with_exact_counts():
    g = _load_runner()
    suites = {suite.id: suite for suite in g.build_suites()}

    # Solar W1 floors measured by the planner for W5-A0 (the last eight for W5-A2), skips excluded.
    w1_floors = {
        "design-graph": 23,
        "cloud-solve-probe": 59,
        "graph-versions": 18,
        "sizing-groups": 52,
        "solar-interchange": 19,
        "solve-commit": 94,
        "routes-schedule": 21,
        "equipment": 24,
        "catalog-gates": 61,
        "solar-apply-plan": 39,
        "local-graph-adapter": 41,
        "local-graph-jobs": 122,
        "local-graph-broker": 51,
        "local-graph-rail": 40,
        "graph-seed": 85,
        "local-graph-seed": 66,
        "seed-product-path": 12,
        "rooftop-acceptance": 6,
    }
    for name, expected in w1_floors.items():
        suite = suites[f"server-w1-{name}"]
        assert suite.expected == expected
        assert suite.kind == "pytest"
        assert suite.cwd == g.SERVER
        # Pin the WHOLE command, not membership: a replaced executable or an
        # added selection argument must fail here (Astra read of #1313, item 4).
        assert suite.argv == g._py_pytest(f"tests/test_w1_{name.replace('-', '_')}.py")
        assert suite.allowed_skip_reasons == (
            (r"live staging probe is opt-in",) if name == "cloud-solve-probe" else ()
        )

    inventory = suites["server-postgres-authority-inventory"]
    # 9 after the annotation authority record was added (was 8). Mirrors
    # the floor in run-all-gates.py; BOTH must move together when the contract
    # file gains a test, and only alongside a re-measured run-all-gates.py floor.
    assert inventory.expected == 9
    assert "tests/test_postgres_authority_inventory_contract.py" in inventory.argv

    annex = suites["server-session-annex-store"]
    # 28 collected, 0 skipped: the PostgreSQL halves run against a fake in
    # place of platform.db, so a no-DB host executes every one of them.
    # 27 -> 28 on 2026-08-13, re-MEASURED alongside the run-all-gates.py floor.
    # 27 was never the collected count -- the file already had 28 tests when
    # #507 registered it -- so this mirror asserted the wrong number from the
    # start and only the registry's silent drift note reported it.
    assert annex.expected == 28
    assert "tests/test_session_annex_store.py" in annex.argv

    static = suites["platform-static"]
    # 183 collected across the 11 *_static.py files minus the 2 DATABASE_URL-
    # gated skips = 181 executed on a no-DB host (re-measured 2026-08-28 with
    # the soft-delete guard card, which both registers
    # test_soft_delete_guard_static.py and closes the standing 172-vs-175 drift
    # the previous note left open). Mirrors the floor in run-all-gates.py; BOTH
    # must move together when a *_static.py file gains a test (#432's 96->102
    # history), and only alongside a re-measured run-all-gates.py floor.
    # Added test_binding_grant_static.py (6 tests) and
    # test_binding_grant_issuance_static.py (20 tests) on 2026-09-28: 182 -> 208.
    # Added test_acceptance_schema_readiness_contract on 2026-10-19: 211 -> 212.
    # Added +26 SP2 invite-only org gate on 2026-10-19: 212 -> 238.
    # Added demo inventory/migration contract regression: 238 -> 239.
    assert static.expected == 267  # Source-catalog row has a dedicated owner.
    assert any(
        str(arg).endswith("platform/tests/test_soft_delete_guard_static.py")
        for arg in static.argv
    )
    assert any(
        str(arg).endswith("platform/tests/test_db_schema_proof_static.py")
        for arg in static.argv
    )
    assert any(
        str(arg).endswith("platform/tests/test_overlay_store_static.py")
        for arg in static.argv
    )

    measured_residual_floors = {
        "da-mutation-apply": 24,
        # 17 -> 19 on 2026-09-03: the relay publishes the supply evidence
        # envelope it already dispatches, so a downstream lane can reuse it
        # (the provider refuses an envelope minted by any other workflow).
        # +1 that the published bytes come from the same $evidence the
        # dispatch output does and the publisher holds no script or token,
        # +1 that the envelope gets its OWN artifact, because the finalizer
        # reads the receipt with _zip_member and that refuses any archive
        # holding more than one file.
        # 19 -> 36 on 2026-09-05 (merge-queue slice A): the builder's group mode
        # (speculative_group_head, the live-queue GraphQL check, the exact-head
        # checkout, the duplicate-supply-set guard) and the dispatcher's merge_group
        # job carry falsifying rows. Mirrors run-all-gates.py; BOTH must move together.
        "build-platform-images-workflow": 53,
        # 2026-09-09 app pause: 72 executed rows without unzip; three readiness rows still run in CI.
        # 72 to 74: group wait budget invariant and its smaller budget falsifying twin.
        # Still 74: the timeout failure path extends the existing falsifying twin.
        "prewarm-staging-cutover-workflow": 75,
        # 2026-09-09 app pause keeps 96 executed rows: next-group receipt becomes web only.
        # 96 -> 106 on 2026-09-10 (mq-admission-gate v1): mq-review's own
        # pull_request admission decision. Still 106 on 2026-09-10
        # (mq-admission-gate v2): the refuted status trigger and its
        # re-decision step are deleted (-2 rows), replaced by a
        # no-status-trigger structural pin and a same-second admission
        # tie-break row (+2 rows). Mirrors run-all-gates.py; BOTH must move
        # together.
        "merge-queue-workflow": 128,
        "platform-release-manifest": 88,
        # 10 -> 17 on 2026-08-18 with the production deploy's second approval
        # mode (administrator self-authorization): 1 acceptance case plus 6
        # parametrized rejection cases for contradictory or under-privileged
        # modes. Mirrors the floor in run-all-gates.py; BOTH must move together.
        "production-web-release": 17,
        # 86 -> 180 on 2026-08-17, alongside the re-measured run-all-gates.py
        # floor (94-test drift: 89e0de06's bulk sweep set 86, never
        # re-measured through #661 + the annotation projection feature +
        # PR #670's post-callback token race fix, +20 cases).
        # 180 -> 685 on 2026-09-02, alongside the re-measured run-all-gates.py
        # floor: 505-test drift over sixteen days and 24 -> 78 test files.
        # Five CI gate-shard-2 logs track the growth 645 -> 659 -> 660 -> 660
        # -> 672, then the integrated tree measured locally at 698 collected /
        # 13 skipped / 685 executed. W4d Slice B then re-measured exact-head
        # Linux CI at 748 collected / 17 skipped / 731 executed after the
        # lossless-handle correction added one gated and one portable case.
        # File sharding needs measured per-shard floors; require execution.
        "web-vitest-1": 1,
        "web-vitest-2": 1,
        "web-vitest-3": 1,
        "web-vitest-4": 1,
        "web-vitest-5": 1,
        "web-vitest-6": 1,
    }
    assert {
        suite_id: suites[suite_id].expected
        for suite_id in measured_residual_floors
    } == measured_residual_floors

    for shard in range(1, 7):
        suite = suites[f"web-vitest-{shard}"]
        assert suite.argv == [
            g._npm(), "run", "test:unit", "--", f"--shard={shard}/6",
            "--exclude=src/site/surfaceGates.test.js",
            "--exclude=src/site/toolCastStageBar.test.js",
            "--maxWorkers=2",
        ]
        assert suite.allowed_vitest_skips == (
            ("src/cad/engineWasmHarness.realwasm.test.js", 1),
            ("src/cadedit/cadEditSurface.test.jsx", 16),
            ("src/cad/engineBatchAtomic.test.js", 12),
            ("src/cad/engineBatchAtomic.test.js", 13),
            ("src/cad/solarLifecycleReplay.test.jsx", 4),
        )
        assert suite.kind == "vitest" and suite.cwd == g.WEB
        assert suite.timeout_s == 900

    restore = suites["server-version-restore"]
    assert restore.expected == 26
    assert restore.allowed_skip_reasons == (
        r"PostgreSQL restore proof requires the EXPLICIT opt-in "
        r"LEAF_RESTORE_PG_PROOF_DB \(a disposable database URL\)\. "
        r"A generic ambient DATABASE_URL must never trigger this test: "
        r"it applies every repository migration and leaves randomized "
        r"manifest, version, and checkout rows behind, which would mutate "
        r"a staging or production database whose URL happens to be in the "
        r"environment\.",
    )


def test_executor_suite_is_registered_with_its_measured_floor():
    """The executor tree ran in NO CI until this registration (the
    WeakValueDictionary assignment-lock no-op fixed in #455 sat undetected for
    exactly that reason). This pin mirrors the floor in run-all-gates.py the
    same way the platform-static pin does: BOTH must move together, and only
    alongside a re-measured run. Floor 136 is the Windows executed count
    (142 collected - 2 opt-in Postgres skips - 4 Windows-only environment
    skips, re-measured 2026-08-07 on this tree); Linux CI executes 140 and
    reports upward drift, the min-across-environments convention.

    "Must move together" is the whole point and is what failed here: the floor
    sat at 111 from 2026-08-06 while the suite grew to 136, so 25 executor
    tests could have vanished with the gate still green. A floor only catches a
    regression from where it was last measured, so drifting above it is a
    silent loss of exactly that much coverage."""
    g = _load_runner()
    executor = {s.id: s for s in g.build_suites()}["executor"]

    assert executor.expected == 136
    # cwd is the REPO ROOT (test_control_plane.py opens
    # executor/contracts/schemas/*.json relative to it) and -P keeps that cwd
    # OFF sys.path so the repo's platform/ package cannot shadow the stdlib
    # during pytest plugin import.
    assert executor.cwd == REPO
    assert "-P" in executor.argv
    assert "executor" in executor.argv
    # The two PostgreSQL adapter tests gate on the suite's own explicit
    # opt-in, never a general ambient DATABASE_URL.
    assert any("POSTGRES_CONTROL_PLANE_TEST_URL" in r
               for r in executor.allowed_skip_reasons)
    # The collision-breaking package anchors: without executor/conftest.py the
    # runner's cwd cannot import `executor.*`, and without bench/__init__.py
    # executor/tests and executor/bench/tests both claim the top-level package
    # name `tests` and co-collection fails.
    assert (REPO / "executor" / "conftest.py").is_file()
    assert (REPO / "executor" / "bench" / "__init__.py").is_file()
    # The suite boots warm-pool servers: the default 2.0s weight would
    # understate it badly and quietly pile it onto the critical shard.
    assert "executor" in g._MEASURED_EST_S


# Floors measured 2026-08-29 in ONE run of all 16 files (237 passed, 34
# skipped, 0 failed); per-file executed counts taken from that run's junit XML.
# The 34 skips are all one reason, LEAF_OPERATOR_TEST_DATABASE_URL unset, which
# no workflow in this repo sets -- so CI executes these same counts.
_OPERATOR_FLOORS = {
    "server-probe-staging-async-job": 24,
    "server-operator-authority": 7,
    "server-operator-credential-rotate": 19,
    "server-operator-egress-boundary": 27,
    "server-operator-external-router-contract": 33,
    "server-operator-external-write": 22,
    "server-operator-identity-bindings": 12,
    "server-operator-identity-bindings-auth-contract": 16,
    "server-operator-integration-drills": 4,
    "server-operator-overlay-runbook": 11,
    "server-operator-principals": 3,
    "server-operator-principals-static": 4,
    "server-operator-production-unreachable": 25,
    "server-operator-router-authz-negative": 106,
    "server-operator-runbooks": 15,
    "server-operator-secret-broker": 31,
    "server-operator-stage-release": 22,
    "server-operator-vocab-freeze": 13,
    "server-operator-worker-boundary": 12,
    "server-operator-worker-cancel": 10,
    "server-operator-worker-router-contract": 21,
}

# Files whose own source carries NO conditional-skip construct. Their suites
# must keep an EMPTY skip allowlist, so a future environment-gated skip FAILS
# the suite instead of quietly eroding its floor.
_OPERATOR_NO_SKIP_FILES = frozenset({
    "server-probe-staging-async-job",
    "server-operator-egress-boundary",
    "server-operator-external-router-contract",
    "server-operator-identity-bindings",
    "server-operator-identity-bindings-auth-contract",
    "server-operator-integration-drills",
    "server-operator-principals-static",
    "server-operator-production-unreachable",
    "server-operator-router-authz-negative",
    "server-operator-secret-broker",
    "server-operator-vocab-freeze",
    "server-operator-worker-boundary",
    "server-operator-worker-cancel",
    "server-operator-worker-router-contract",
})


def test_operator_suites_are_registered_with_their_measured_floors():
    """The operator control plane ran in NO CI until this registration.

    Sixteen files and 271 tests -- production unreachability, the egress
    boundary, authority and principals, the worker boundary -- were in no
    workflow and no Suite, and three pins rotted through that hole before
    anyone noticed: #746 mounted POST /api/operator/worker/cancel without
    amending the route pin, #810 changed agent_policy.json without re-pinning
    its content SHA, and #680 retired the production deploy's two-person rule
    without updating the two O5 workflow-string pins. #815 hit the same hole
    from the other side, finding the fastapi 0.110 _IncludedRouter reshape had
    blinded the route walk to 6 of 204 leaves under a green gate.

    This mirrors the floors in run-all-gates.py exactly as the executor and
    platform-static pins do: BOTH must move together, and only alongside a
    re-measured run. A floor only catches a regression from where it was last
    measured, so drifting above it is a silent loss of exactly that much
    coverage."""
    g = _load_runner()
    suites = {s.id: s for s in g.build_suites()}

    missing = sorted(set(_OPERATOR_FLOORS) - set(suites))
    assert not missing, f"operator suites vanished from the catalog: {missing}"

    assert {sid: suites[sid].expected for sid in _OPERATOR_FLOORS} == _OPERATOR_FLOORS

    # EVERY test_operator_*.py file is registered. A new one must join the
    # catalog in the same PR, or it lands invisible to CI exactly as these
    # sixteen did.
    on_disk = {p.name for p in (REPO / "server" / "tests").glob("test_operator_*.py")}
    registered = {
        arg.rsplit("/", 1)[-1]
        for sid in _OPERATOR_FLOORS
        for arg in suites[sid].argv
        if isinstance(arg, str) and arg.startswith("tests/test_operator_")
    }
    assert on_disk == registered, (
        "every server/tests/test_operator_*.py must be registered here; "
        f"unregistered: {sorted(on_disk - registered)}")

    for sid in _OPERATOR_FLOORS:
        suite = suites[sid]
        assert suite.cwd == REPO / "server", sid
        if sid in _OPERATOR_NO_SKIP_FILES:
            assert suite.allowed_skip_reasons == (), (
                f"{sid}'s file carries no conditional skip; an allowlist here "
                "would let a future skip erode the floor silently")
        else:
            # The ONLY sanctioned skip is the operator Postgres opt-in, which
            # no workflow sets. Any other allowance is a widened exception and
            # must be argued for on its own.
            assert suite.allowed_skip_reasons == (
                r"LEAF_OPERATOR_TEST_DATABASE_URL not set",), sid

    # The behavioral O5 test spawns bash 14 times; at the 2.0s default the
    # packer would badly understate it and quietly make it a shard's critical
    # path (the failure mode the 2026-08-17 cost refresh was written for).
    assert "server-operator-production-unreachable" in g._MEASURED_EST_S


def test_w4g7b_contract_v3_server_suites_are_registered_with_measured_floors():
    """W4g-7b: non-associative LINEAR and ALIGNED dimensions through contract
    v3, server side. Mirrors the floors in run-all-gates.py; BOTH must move
    together, and only alongside a re-measured run. test_w4g7b_02s/03s/04s
    each carry one accoreconsole canary
    (`@pytest.mark.skipif(not ACCORECONSOLE.exists(), ...)`), a visible skip
    on a runner with no local AutoCAD console; their floors are the
    counts that execute WITHOUT it, and only the resolver reason may skip."""
    g = _load_runner()
    suites = {s.id: s for s in g.build_suites()}

    floors = {
        "server-w4g7b-00s": 32,
        "server-w4g7c-01s": 19,
        "server-w4g7c-02s": 25,
        "server-w4g7c-03s": 37,
        "server-w4g7b-01s": 58,
        "server-w4g7b-02s": 64,
        "server-w4g7b-03s": 40,
        "server-w4g7b-04s": 57,
        "server-w4g7b-06i": 2,
    }
    assert {sid: suites[sid].expected for sid in floors} == floors

    for sid in floors:
        assert suites[sid].cwd == g.SERVER, sid

    canary_reason = r"no AutoCAD console found; .+"
    for sid in ("server-w4g7b-00s", "server-w4g7b-01s"):
        assert suites[sid].allowed_skip_reasons == (), sid
    for sid in ("server-w4g7b-02s", "server-w4g7b-03s", "server-w4g7b-04s"):
        assert suites[sid].allowed_skip_reasons == (canary_reason,), sid
    # 06i uses the same console resolver reason as the sibling canaries.
    assert suites["server-w4g7b-06i"].allowed_skip_reasons == (
        canary_reason,), "server-w4g7b-06i"


def test_entity_scope_suites_are_registered_with_measured_floors():
    """SSD1 element 17: the binding, admission and backedge identity suites run
    in native CI. Mirrors the floors in run-all-gates.py; BOTH move together,
    and only alongside a re-measured run. No row in them may skip."""
    g = _load_runner()
    suites = {s.id: s for s in g.build_suites()}

    floors = {
        "server-entity-scope-binding": 75,
        "server-entity-scope-admission": 53,
        "server-backedge-author-identity": 44,
        "server-entity-scope-transport": 47,
        "server-entity-scope-containment": 104,
    }
    assert {sid: suites[sid].expected for sid in floors} == floors
    for sid in floors:
        assert suites[sid].cwd == g.SERVER, sid
        assert suites[sid].allowed_skip_reasons == (), sid


def test_studio_suites_are_registered_with_measured_floors():
    g = _load_runner()
    suites = {s.id: s for s in g.build_suites()}

    for sid in (
        "scripts-solar-w1-studio-string-add",
        "scripts-solar-w1-studio-string-delete",
        "scripts-solar-w1-studio-string-multi-add",
        "scripts-solar-w1-studio-solve",
    ):
        assert sid in suites, sid
        assert sid in g._MEASURED_EST_S, sid
        assert g._MEASURED_EST_S[sid] > g._DEFAULT_EST_S, sid


def test_host_capability_ci_producers_cover_unit_and_postgres_modules(tmp_path, monkeypatch):
    """ReciPDF host capability proofs run in the existing unit and PG producers."""
    import re
    import textwrap
    import xml.etree.ElementTree as ET

    import pytest

    g = _load_runner()
    suites = g.build_suites()
    expected = {
        "server-campaign-capability-job": ("tests/test_campaign_capability_job.py", 24),
        "server-campaign-capability-job-access": ("tests/test_campaign_capability_job_access.py", 6),
        "server-campaign-capability-api": ("tests/test_campaign_capability_api.py", 42),
        "server-build-receipts": ("tests/test_build_receipts.py", 9),
    }
    partition = [suite for shard in g.partition_suites(suites, 8) for suite in shard]
    fingerprint = g.catalog_fingerprint(suites)
    for sid, (target, floor) in expected.items():
        matches = [suite for suite in suites if suite.id == sid]
        assert len(matches) == 1, sid
        suite = matches[0]
        assert suite.kind == "pytest" and suite.cwd == g.SERVER
        assert suite.argv == g._py_pytest(target)
        assert suite.expected == floor
        assert suite.allowed_skip_reasons == ()
        assert suite.allowed_vitest_skips == ()
        assert not suite.db_gated and not suite.opt_in_env
        assert sum(target in item.argv for item in suites) == 1
        assert sum(item.id == sid for item in partition) == 1
        assert g.catalog_fingerprint([item for item in suites if item.id != sid]) != fingerprint
    assert all("tests/test_campaign_capability_api_postgres.py" not in s.argv for s in suites)

    workflow = (REPO / ".github/workflows/upload-authority-postgres.yml").read_text(
        encoding="utf-8"
    )
    # Match active YAML lines and step run bodies, not comments or trigger names.
    paths = workflow.split("  pull_request:\n", 1)[1].split("  workflow_dispatch:", 1)[0]
    required_paths = {
        "platform/campaign_capabilities.py",
        "platform/campaign_enrollment.py",
        "platform/campaign_execution.py",
        "platform/campaigns.py",
        "platform/tests/test_campaign_capabilities.py",
        "server/campaign_capability_api.py",
        "server/campaign_capability_job.py",
        "server/campaign_bridge.py",
        "server/routers/campaigns.py",
        "server/routers/jobs.py",
        "server/build_receipts.py",
        "server/tool_loader.py",
        "server/tool_validate.py",
        "server/deps.py",
        "server/tests/test_campaign_capability_job.py",
        "server/tests/test_campaign_capability_job_access.py",
        "server/tests/test_campaign_capability_api.py",
        "server/tests/test_campaign_capability_api_postgres.py",
    }
    for path in required_paths:
        assert f"      - '{path}'" in paths.splitlines(), path
    job = workflow.split("  postgres-authority:\n", 1)[1]
    service, steps_text = job.split("    steps:\n", 1)
    assert "        image: postgres:16" in service.splitlines()
    assert "      DATABASE_URL: postgresql://postgres:postgres@127.0.0.1:5432/leaf_test" in service.splitlines()
    assert "      PYTEST_DISABLE_PLUGIN_AUTOLOAD: '1'" in service.splitlines()
    assert "          python-version: '3.12'" in steps_text.splitlines()
    install = steps_text.split("      - name: Install test dependencies\n", 1)[1].split("      - name:", 1)[0]
    for dependency in ("server", "platform", "da"):
        assert f"          -r {dependency}/requirements.txt" in install.splitlines()
    steps = re.split(r"^      - (?:name|uses): ", steps_text, flags=re.MULTILINE)[1:]
    runs = [step.split("        run: |\n", 1)[1] for step in steps if "        run: |\n" in step]
    active_runs = "\n".join(
        line for run in runs for line in run.splitlines()
        if not line.lstrip().startswith("#")
    )
    assert len(re.findall(
        r"python -m pytest[^\n]* tests/test_jobs_callbacks_postgres\.py(?:[);\s]|$)",
        active_runs,
    )) == 1
    callback = next(run for run in runs if "python -m pytest -q -rs tests/test_jobs_callbacks_postgres.py" in run)
    assert 'if [[ "${out,,}" == *skipped* ]]; then' in callback
    producers = [
        ("../platform/tests/test_campaign_capabilities.py", "test_campaign_capabilities", "host-capability-platform", {
            "test_host_grant_exact_authority_read_preserves_state",
            "test_completed_link_recovers_missing_settlement_from_exact_replay",
            "test_link_state_alone_cannot_complete_task",
        }),
        ("tests/test_campaign_capability_api_postgres.py", "test_campaign_capability_api_postgres", "host-capability-api", {
            "test_real_postgres_capability_api_two_uses_and_unknown_outcome",
        }),
    ]
    for target, module, report_prefix, required in producers:
        command = f'if python -m pytest -q -rs {target} --junitxml="$report" >"$report.log" 2>&1; then'
        matches = [step for step in steps if "        run: |\n" in step and
                   any(line.strip() == command for line in
                       step.split("        run: |\n", 1)[1].splitlines())]
        assert len(matches) == 1, target
        step = matches[0]
        assert "        working-directory: server" in step.splitlines()
        run = textwrap.dedent(step.split("        run: |\n", 1)[1])
        assert f'report=$(mktemp "$RUNNER_TEMP/{report_prefix}.XXXXXX.xml")' in run.splitlines()
        assert '  pytest_exit=$?\n  tail -100 "$report.log"\n  exit "$pytest_exit"' in run
        assert active_runs.count(command) == 1
        verifier = run.split('python - "$report" <<\'PY\'\n', 1)[1].split("\nPY", 1)[0]
        report = tmp_path / f"{module}.xml"
        monkeypatch.setattr(sys, "argv", ["verify-junit", str(report)])

        def check(names, *, classname=module, bad_node=None):
            root = ET.Element("testsuites")
            suite = ET.SubElement(root, "testsuite")
            for name in names:
                case = ET.SubElement(suite, "testcase", classname=classname, name=name)
                if bad_node:
                    ET.SubElement(case, bad_node)
            ET.ElementTree(root).write(report, encoding="utf-8")
            exec(compile(verifier, "<workflow-junit-verifier>", "exec"), {})

        # Run the actual inline verifier against reports with producer identities.
        check(sorted(required))
        check([name + "[variant]" for name in sorted(required)])
        with pytest.raises(SystemExit):
            check([])
        for node in ("skipped", "error", "failure"):
            with pytest.raises(SystemExit):
                check(sorted(required), bad_node=node)
        with pytest.raises(SystemExit):
            check(sorted(required), classname="test_unrelated_module")
        for missing in required:
            with pytest.raises(SystemExit):
                check(sorted(required - {missing}) + ["test_unrelated_case"])
        report.unlink()
        with pytest.raises(FileNotFoundError):
            exec(compile(verifier, "<workflow-junit-verifier>", "exec"), {})


def test_test_gate_workflow_shards_and_fans_in():
    """Pins the CI shape the completeness proof depends on: shard jobs run the
    runner with shard flags AND write result JSON; a fan-in job that KEEPS the
    job id `gate` / name `run-all-gates` (build-platform-images.yml `needs:`
    this exact reusable job — the repo's only enforceable gate edge) verifies
    the shard set; fail-fast stays off so a cancelled shard cannot destroy the
    proof; the browser install still precedes the shard run."""
    workflow = (REPO / ".github" / "workflows" / "test-gate.yml").read_text(
        encoding="utf-8"
    )
    install_dependencies = workflow.index("name: Install web dependencies")
    install_browser = workflow.index("npx playwright install")
    run_shard = workflow.index("name: Run gate shard")
    assert install_dependencies < install_browser < run_shard
    assert "--shard-count" in workflow and "--shard-index" in workflow
    assert "--result-json" in workflow
    assert "--verify-shard-results" in workflow
    assert "fail-fast: false" in workflow
    assert "name: run-all-gates" in workflow
    # The fan-in must not pass on artifact presence alone: it also requires
    # the shard matrix job itself to have succeeded.
    assert "needs.shards.result" in workflow


def test_test_gate_browser_install_makes_no_apt_call():
    """The chromium step must never shell out to apt again.

    `playwright install-deps` / `install --with-deps` runs apt-get against
    azure.archive.ubuntu.com, and across runs 31053425827, 31058750214 and
    31058651157 (2026-08-05) that mirror served 7 of 24 shard-jobs at
    35-100 kB/s. Every shard fetched the SAME 21.1 MB, so an unlucky draw
    cost that one shard 3.5 to 10 minutes for bytes its siblings got in
    under 3 seconds: gate-shard-3 ran 730s against siblings at 109-181s
    while its actual suites took 60s, the same 60s gate-shard-4 spent. It
    read as a shard-assignment imbalance and was not one; the slow index
    moved run to run (3, then 0, then 2 and 6).

    The 21.1 MB is 9 FONT packages (CJK, Thai, Cyrillic, X bitmap). Every
    library chromium needs to LAUNCH is already on the ubuntu-latest image,
    and the two suites that launch it assert on English DOM text with no
    pixel comparison, so the fonts buy this gate nothing. Restoring either
    flag restores the tail latency, so pin their absence from the step.
    """
    workflow = (REPO / ".github" / "workflows" / "test-gate.yml").read_text(
        encoding="utf-8"
    )
    # Slice the STEP, not the file: the comment above it names both flags on
    # purpose (it tells the next reader when restoring them is right).
    step = workflow.index("name: Install Chromium for browser proofs")
    end = workflow.index("name: Upload shard result and logs")
    browser_step = workflow[step:end]
    assert "npx playwright install chromium" in browser_step
    assert "--with-deps" not in browser_step
    assert "install-deps" not in browser_step


def test_test_gate_workflow_tree_identity_reuse_shape():
    """Pins the tree-identity skip's fail-closed seams (operator decision D3,
    2026-08-05). The probe may only run for exact-ref workflow_call runs and
    may never fail the build; the shards run unless a VERIFIED proof says
    otherwise; the fan-in re-verifies the bound proof itself, asserts the
    shards were skipped (not failed) on the reuse path, mints the proof only
    behind the two-condition full verdict, and exports the proven tree the
    build workflow refuses to push without."""
    workflow = (REPO / ".github" / "workflows" / "test-gate.yml").read_text(
        encoding="utf-8"
    )
    # Probe scope + can't-redden posture.
    assert "if: ${{ inputs.ref != '' }}" in workflow
    probe_at = workflow.index("\n  probe:\n")
    shards_at = workflow.index("\n  shards:\n")
    gate_at = workflow.index("\n  gate:\n")
    assert probe_at < shards_at < gate_at
    probe_block = workflow[probe_at:workflow.index("\n  s3-proof:\n")]
    assert "continue-on-error: true" in probe_block
    # Provenance comes from artifact metadata, never from the file: same-repo
    # origin and the gate-workflow allowlist are both checked in the probe.
    assert "head_repository_id" in probe_block
    assert ".github/workflows/test-gate.yml|.github/workflows/build-platform-images.yml" \
        in probe_block
    # The runs API answers a bare path today (verified live), but other
    # GitHub surfaces render `path@ref`; the probe strips a suffix before the
    # exact allowlist match so the skip cannot silently die on either shape.
    assert 'path="${path%%@*}"' in probe_block
    assert "select(.expired | not)" in probe_block
    # Shards skip ONLY on a verified reuse; a skipped/failed probe falls
    # through to the full gate.
    shards_block = workflow[shards_at:gate_at]
    assert "needs: [probe, s3-proof]" in shards_block
    assert "if: ${{ !cancelled() && needs.probe.outputs.reuse != 'true' && needs.s3-proof.outputs.reuse != 'true' }}" \
        in shards_block
    # Fan-in: reuse path re-verifies the proof against its own checkout and
    # requires the shards to have been SKIPPED, not failed.
    gate_block = workflow[gate_at:]
    assert "needs: [probe, s3-proof, shards]" in gate_block
    assert "--verify-gate-proof" in gate_block
    assert "--expect-tree" in gate_block
    assert 'test "$SHARD_JOB_RESULT" = "skipped"' in gate_block
    # Full path still requires both conditions and mints the tree-bound proof
    # in the same step, so a proof can never outlive a red verdict.
    assert 'test "$SHARD_JOB_RESULT" = "success"' in gate_block
    assert "--emit-proof" in gate_block
    assert "name: gate-proof-${{ steps.tree.outputs.value }}" in gate_block
    assert "overwrite: true" in gate_block
    # The proven tree is exported for build-platform-images.yml's pre-push
    # binding check.
    assert "proven_tree: ${{ steps.tree.outputs.value }}" in workflow
    assert "value: ${{ jobs.gate.outputs.proven_tree }}" in workflow
    # The probe and fan-in read cross-run artifacts through the Actions API.
    assert "actions: read" in workflow


def _s3_proof_job():
    workflow = (REPO / ".github/workflows/test-gate.yml").read_text(encoding="utf-8")
    return workflow.split("\n  s3-proof:\n", 1)[1].split("\n  shards:\n", 1)[0]


def test_s3_proof_workflow_boundary_and_skip_shape():
    workflow = (REPO / ".github/workflows/test-gate.yml").read_text(encoding="utf-8")
    job = _s3_proof_job()
    header = job.split("    steps:\n", 1)[0]
    trusted = ("github.ref == 'refs/heads/main' && (inputs.ref == '' || inputs.ref == github.sha) "
               "&& (github.event_name == 'push' || github.event_name == 'workflow_dispatch')")
    assert "if: ${{ !cancelled() && needs.probe.outputs.reuse != 'true' && " + trusted + " }}" in header
    assert "continue-on-error: true" in header
    assert "needs: probe" in header
    assert "ref: ${{ github.sha }}" in job
    assert "role-to-assume: ${{ secrets.AWS_ECR_PUSH_ROLE }}" in job
    assert "aws-actions/configure-aws-credentials@v6.1.0" in job
    assert "aws-region: us-east-1" in job
    assert '"aws", "s3api", "get-object"' in job
    assert '"--key", f"mq/leaf-web-demo/selection/gate-proof/{tree}.json"' in job
    assert "list-objects" not in job
    assert 'metadata.get("tree") != tree' in job
    assert 'metadata.get("producer-project") != "leaf-ci-leaf-web-demo"' in job
    assert '"--verify-gate-proof", str(path)' in job
    assert '"--expect-tree", tree' in job
    both_miss = "needs.probe.outputs.reuse != 'true' && needs.s3-proof.outputs.reuse != 'true'"
    shards = workflow.split("\n  shards:\n", 1)[1].split("\n  gate:\n", 1)[0]
    assert "if: ${{ !cancelled() && " + both_miss + " }}" in shards
    for name in ("Retrieve all eight main", "Download shard results", "Verify the complete gate",
                 "Download recent gate-proof", "Store this run's tree-bound", "Publish the tree-bound"):
        step = next(s for s in workflow.split("      - name: ") if s.startswith(name))
        assert both_miss in next(line for line in step.splitlines() if line.strip().startswith("if:"))
    step = next(s for s in workflow.split("      - name: ") if s.startswith("Re-verify the S3"))
    assert "needs.s3-proof.outputs.reuse == 'true'" in step
    assert "--verify-gate-proof" in step and '--expect-tree "$TREE"' in step
    assert 'test "$SHARD_JOB_RESULT" = "skipped"' in step
    assert "Gate proof source: s3" in step


@pytest.mark.parametrize("case", ["hit", "miss", "denied", "tree", "project", "invalid", "error"],
                         ids=["hit", "miss", "denied", "tree", "project", "invalid", "error"])
def test_s3_proof_decision_falls_back_on_every_failure(case, tmp_path, monkeypatch, capsys):
    import json
    import textwrap

    script = textwrap.dedent(_s3_proof_job().split("        run: |\n", 1)[1])
    tree = "a" * 40
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: tree + "\n")
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        assert kwargs["check"] is True
        assert kwargs["timeout"] == 60
        if command[0] == "aws":
            assert command[:3] == ["aws", "s3api", "get-object"]
            assert command[command.index("--bucket") + 1] == "leaf-mq-transport-807034087062-us-east-1"
            assert command[command.index("--key") + 1] == f"mq/leaf-web-demo/selection/gate-proof/{tree}.json"
            if case in ("miss", "denied"):
                raise subprocess.CalledProcessError(1, command, stderr=case)
            if case == "error":
                return SimpleNamespace(stdout="not-json")
            Path(command[7]).write_text('{"kind":"leaf-gate-proof"}', encoding="utf-8")
            return SimpleNamespace(stdout=json.dumps({"Metadata": {
                "tree": "b" * 40 if case == "tree" else tree,
                "producer-project": "foreign" if case == "project" else "leaf-ci-leaf-web-demo",
            }}))
        assert command == ["python", "scripts/run-all-gates.py", "--verify-gate-proof",
                           str(tmp_path / "s3-gate-proof.json"), "--expect-tree", tree]
        if case == "invalid":
            raise subprocess.CalledProcessError(1, command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", run)
    exec(compile(script, "s3-proof-step", "exec"), {})
    result = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert result["reuse"] == ("true" if case == "hit" else "false")
    assert bool(result["proof"]) == (case == "hit")
    assert len(calls) == (2 if case in ("hit", "invalid") else 1)
    assert len(capsys.readouterr().out.splitlines()) == (0 if case == "hit" else 1)


def test_spawn_failure_is_retryable_fail_row(tmp_path):
    g = _load_runner()
    suite = g.Suite("spawn-victim", "spawn victim", "script", SCRIPTS,
                    [str(SCRIPTS / "definitely-missing-binary-xyz.exe")], None)
    res = g.run_suite(suite, tmp_path, attempt=1)  # must NOT raise
    assert res.status == "FAIL"
    assert "spawn failure" in res.note
    log_text = (tmp_path / "spawn-victim.log").read_text(encoding="utf-8")
    assert "[SPAWN FAILURE]" in log_text


def test_fault_injection_hits_first_attempt_only(tmp_path, monkeypatch):
    g = _load_runner()
    monkeypatch.setenv("LEAF_GATE_FAULT_INJECT", "fault-drill:spawn")
    ok_argv = [sys.executable, "-c", "raise SystemExit(0)"]
    suite = g.Suite("fault-drill", "fault drill", "script", SCRIPTS, ok_argv, None)
    first = g.run_suite(suite, tmp_path, attempt=1)
    second = g.run_suite(suite, tmp_path, attempt=2)
    assert first.status == "FAIL"
    assert "spawn failure" in first.note
    assert second.status == "PASS"


def test_end_to_end_injected_spawn_127_survives_as_retry(tmp_path):
    env = {**os.environ, "LEAF_GATE_FAULT_INJECT": "server-context-packet:spawn"}
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "run-all-gates.py"),
         "--only", "server-context-packet", "--log-dir", str(tmp_path)],
        cwd=str(REPO), env=env, capture_output=True, text=True, timeout=300,
        encoding="utf-8", errors="replace",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "flaked; passed on attempt 2" in proc.stdout
    assert "1 PASS  0 FAIL" in proc.stdout


def test_clean_env_scrubs_sandbox_activation_and_credentials(monkeypatch):
    g = _load_runner()
    names = (
        "LEAF_AUTHOR_SANDBOX_PROVIDER",
        "LEAF_TOOL_SANDBOX_PROVIDER",
        "LEAF_AUTHORED_EXECUTION",
        "E2B_API_KEY_FILE",
        "LEAF_SANDBOX_BROKER_HOST",
    )
    for name in names:
        monkeypatch.setenv(name, f"ambient-{name}")
    cleaned = g.clean_env()
    for name in names:
        assert name not in cleaned


def test_windows_command_shim_uses_command_interpreter_and_windows_quoting():
    g = _load_runner()
    original = [
        r"C:\Program Files\nodejs\npx.cmd",
        "tsc",
        "--project",
        r"C:\repo with spaces\tsconfig.json",
    ]

    command, use_shell, interpreter = g.normalize_spawn_command(
        original,
        os_name="nt",
        command_interpreter=r"C:\Windows\System32\cmd.exe",
    )

    assert command == subprocess.list2cmdline(original)
    assert use_shell is True
    assert interpreter == r"C:\Windows\System32\cmd.exe"
    assert original == [
        r"C:\Program Files\nodejs\npx.cmd",
        "tsc",
        "--project",
        r"C:\repo with spaces\tsconfig.json",
    ]


def test_spawn_normalization_leaves_linux_and_native_windows_commands_unchanged():
    g = _load_runner()
    linux = ["npx", "tsc", "--noEmit"]
    windows_exe = [r"C:\nodejs\node.exe", "script.js"]

    assert g.normalize_spawn_command(linux, os_name="posix") == (linux, False, None)
    assert g.normalize_spawn_command(windows_exe, os_name="nt") == (
        windows_exe, False, None
    )


def test_playwright_reporting_wrapper_keeps_web_server_in_the_original_config_directory(
        tmp_path, monkeypatch):
    # Playwright resolves webServer.cwd against the config file; the CI wrapper lives in the
    # report directory, so an unmapped webServer ran `npm run dev` there and every first attempt failed.
    g = _load_runner()
    trusted = tmp_path / "reporters"
    trusted.mkdir()
    monkeypatch.setenv("LEAF_TRUSTED_CI_DIR", str(trusted))
    web = tmp_path / "web"
    web.mkdir()
    absolute = (tmp_path / "elsewhere").resolve()
    config = web / "playwright.fixture.config.mjs"
    config.write_text(
        "export default {testDir: './tests', webServer: [\n"
        "  {command: 'npm run dev', port: 5173},\n"
        "  {command: 'npm run api', cwd: 'server'},\n"
        "  {command: 'npm run other', cwd: " + json.dumps(str(absolute)) + "}]};\n",
        encoding="utf-8")
    single = web / "playwright.single.config.mjs"
    single.write_text("export default {webServer: {command: 'npm run dev'}};\n", encoding="utf-8")
    report = tmp_path / "report"
    suite = g.Suite("wrapper-fixture", "wrapper fixture", "playwright", web,
                    ["npx", "playwright", "test", "--config", config.name], None)
    command = g.reporting_command(suite, suite.argv, {"LEAF_TEST_REPORT_DIR": str(report)})
    wrapper = Path(command[command.index("--config") + 1])
    assert wrapper.parent == report
    text = wrapper.read_text(encoding="utf-8")
    assert "const base = " + json.dumps(str(web.resolve())) in text
    assert "cwd: rebase(item.cwd || '.')" in text
    assert "config.webServer.map(server) : server(config.webServer)" in text

    node = shutil.which("node")
    if node is None:
        return
    def web_servers(path):
        script = ("import c from " + json.dumps(path.as_uri())
                  + "; process.stdout.write(JSON.stringify(c.webServer));")
        proc = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True,
                              text=True, timeout=60, encoding="utf-8", errors="replace")
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)
    servers = web_servers(wrapper)
    assert [Path(s["cwd"]) for s in servers] == [web.resolve(), (web / "server").resolve(), absolute]
    assert [s["command"] for s in servers] == ["npm run dev", "npm run api", "npm run other"]
    assert servers[0]["port"] == 5173

    suite.argv[-1] = single.name
    command = g.reporting_command(suite, suite.argv, {"LEAF_TEST_REPORT_DIR": str(tmp_path / "r2")})
    single_server = web_servers(Path(command[command.index("--config") + 1]))
    assert Path(single_server["cwd"]) == web.resolve()


def _summary_suite(g, *, expected, reason, allowed=()):
    output = (
        f"SKIPPED [1] fake_test.py:7: {reason}\n"
        "1 passed, 1 skipped in 0.01s\n"
    )
    return g.Suite(
        "skip-victim", "skip victim", "pytest", SCRIPTS,
        [sys.executable, "-c", f"print({output!r})"], expected,
        allowed_skip_reasons=allowed,
    )


def test_non_allowlisted_pytest_skip_fails_gate(tmp_path):
    g = _load_runner()
    result = g.run_suite(
        _summary_suite(g, expected=1, reason="unexpected dependency gap"),
        tmp_path,
    )
    assert result.status == "FAIL"
    assert "non-allowlisted skip" in result.note


def test_allowlisted_skip_passes_only_when_executed_floor_is_met(tmp_path):
    g = _load_runner()
    reason = "known optional integration unavailable"
    allowed = (r"known optional integration unavailable",)

    passing = g.run_suite(
        _summary_suite(g, expected=1, reason=reason, allowed=allowed), tmp_path)
    deficient = g.run_suite(
        _summary_suite(g, expected=2, reason=reason, allowed=allowed), tmp_path)

    assert passing.status == "PASS"
    assert deficient.status == "FAIL"
    assert "executed-count regression: expected >= 2, got 1" in deficient.note


def test_all_skipped_pytest_suite_fails_even_when_reason_is_allowlisted(tmp_path):
    g = _load_runner()
    output = (
        "SKIPPED [1] fake_test.py:7: known optional integration unavailable\n"
        "1 skipped in 0.01s\n"
    )
    suite = g.Suite(
        "all-skip", "all skip", "pytest", SCRIPTS,
        [sys.executable, "-c", f"print({output!r})"], 0,
        allowed_skip_reasons=(r"known optional integration unavailable",),
    )

    result = g.run_suite(suite, tmp_path)

    assert result.status == "FAIL"
    assert "ALL skipped: no coverage" in result.note


# --- ephemeral PostgreSQL in native CI ------------------------------------- #
# .codebuild/ci.sh starts a throwaway PostgreSQL and exports
# LEAF_GATE_DATABASE_URL + LEAF_GATE_REQUIRE_DATABASE=1. The runner hands that
# DSN, as DATABASE_URL, to db_gated and uses_database suites ONLY, and a
# "no database" skip stops being tolerated the moment a DSN reached the child.
_GATE_DSN = "postgresql://postgres@127.0.0.1:5432/leaf_gate_fixture"
_DATABASE_SUITE_IDS = (
    "server-lab-run-store",
    "server-project-reference-materials",
    "server-w1-commit-solve-adapter", "server-jobs-tenant-inflight-cap",
    "server-drawing-authority-postgres", "server-agent-gate-postgres",
    "server-agent-ops-postgres", "server-broker-pg-store",
    "server-guest-caps-postgres", "server-jobs-callbacks-postgres",
    "server-session-store-postgres", "server-reconcile-sessions-authority",
    "platform-static", "server-cad-timing-client-delivery",
)


def _clear_gate_database_env(monkeypatch):
    for name in ("LEAF_GATE_DATABASE_URL", "LEAF_GATE_REQUIRE_DATABASE", "DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)


def _database_suite(g, tmp_path, sid, *, uses_database=True, db_gated=False):
    """A fake pytest child that records the DATABASE_URL it was handed and
    reports one pass plus one 'no database' skip."""
    seen = tmp_path / f"{sid}.seen"
    code = (
        "import os, pathlib\n"
        f"pathlib.Path({str(seen)!r}).write_text(os.environ.get('DATABASE_URL', '')"
        " + '|' + str('LEAF_GATE_DATABASE_URL' in os.environ), encoding='utf-8')\n"
        "print('SKIPPED [1] fake_test.py:7: DATABASE_URL is not set')\n"
        "print('1 passed, 1 skipped in 0.01s')\n"
    )
    suite = g.Suite(sid, sid, "pytest", SCRIPTS, [sys.executable, "-c", code], 1,
                    uses_database=uses_database, db_gated=db_gated,
                    database_skip_reasons=(r"DATABASE_URL is not set",))
    return suite, seen


def test_lab_run_store_gate_registration():
    g = _load_runner()
    suite = next(s for s in g.build_suites() if s.id == "server-lab-run-store")
    assert suite.argv == g._py_pytest("tests/test_lab_run_store.py")
    assert suite.kind == "pytest" and suite.expected == 27
    assert suite.uses_database and not suite.db_gated
    assert suite.allowed_skip_reasons == ()
    assert suite.database_skip_reasons == (r"platform DB unreachable: .+",)
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    assert selection["mandatory_suite_ids"].count(suite.id) == 1


def test_database_suites_take_the_gate_dsn_and_no_longer_allowlist_its_absence():
    g = _load_runner()
    suites = {suite.id: suite for suite in g.build_suites()}
    # The managed browser stack reads PostgreSQL overlays in every case.
    # DB-less release producers must report that prerequisite as a suite skip.
    assert suites["web-link-service-flow"].db_gated
    assert suites["web-link-service-flow"].uses_database
    # Corpus jobs require the real gate database; absent prerequisites cannot
    # turn their execution or kernel-cage cases into accepted skips.
    corpus = suites["server-lab-corpus-executor"]
    assert corpus.uses_database and corpus.db_gated
    assert corpus.expected == 14
    assert corpus.allowed_skip_reasons == corpus.database_skip_reasons == ()
    for sid in _DATABASE_SUITE_IDS:
        suite = suites[sid]
        assert suite.uses_database, sid
        assert suite.database_skip_reasons, sid
        # The DATABASE_URL skip lives ONLY in database_skip_reasons now, so it
        # is revoked whenever the gate supplies a database.
        assert not any("DATABASE_URL" in reason for reason in suite.allowed_skip_reasons), sid
        assert "postgres" in g.conflict_resources(suite), sid
        assert "PostgreSQL" in g.serial_suite_reason(suite), sid
    for suite in suites.values():
        if suite.database_skip_reasons:
            assert suite.uses_database, suite.id
        if suite.uses_database or suite.db_gated:
            assert "postgres" in g.conflict_resources(suite), suite.id


def test_gate_database_url_precedence_and_children_never_inherit_the_gate_vars(
        monkeypatch, tmp_path):
    g = _load_runner()
    _clear_gate_database_env(monkeypatch)
    monkeypatch.setattr(g, "REPO", tmp_path)  # no platform/.env.local here
    assert g.gate_database_url() == ""
    monkeypatch.setenv("DATABASE_URL", "postgresql://ambient/db")
    assert g.gate_database_url() == "postgresql://ambient/db"
    monkeypatch.setenv("LEAF_GATE_DATABASE_URL", _GATE_DSN)
    assert g.gate_database_url() == _GATE_DSN
    monkeypatch.setenv("LEAF_GATE_REQUIRE_DATABASE", "1")
    assert g.database_required()
    cleaned = g.clean_env()
    assert "LEAF_GATE_DATABASE_URL" not in cleaned
    assert "LEAF_GATE_REQUIRE_DATABASE" not in cleaned


def test_probe_connects_with_exactly_the_dsn_it_returns(monkeypatch):
    g = _load_runner()
    _clear_gate_database_env(monkeypatch)
    monkeypatch.setenv("LEAF_GATE_DATABASE_URL", _GATE_DSN)
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, "REACHABLE\n", "")

    monkeypatch.setattr(g.subprocess, "run", fake_run)
    assert g.probe_platform_db() == (True, "REACHABLE", _GATE_DSN)
    assert seen["DATABASE_URL"] == _GATE_DSN
    assert "LEAF_GATE_DATABASE_URL" not in seen


def test_without_a_gate_database_the_offline_half_runs_and_the_skip_is_tolerated(
        monkeypatch, tmp_path):
    g = _load_runner()
    _clear_gate_database_env(monkeypatch)

    def must_not_probe():
        raise AssertionError("a DB-less checkout must not probe for a uses_database suite")

    monkeypatch.setattr(g, "probe_platform_db", must_not_probe)
    suite, seen = _database_suite(g, tmp_path, "db-less")
    result = g.run_suite(suite, tmp_path)
    assert result.status == "PASS", result.note
    assert seen.read_text(encoding="utf-8") == "|False"


def test_gate_dsn_reaches_only_database_suites_and_revokes_the_no_database_skip(
        monkeypatch, tmp_path):
    g = _load_runner()
    _clear_gate_database_env(monkeypatch)
    monkeypatch.setenv("LEAF_GATE_DATABASE_URL", _GATE_DSN)
    monkeypatch.setattr(g, "probe_platform_db", lambda: (True, "REACHABLE", _GATE_DSN))

    db_suite, db_seen = _database_suite(g, tmp_path, "db-user")
    db_result = g.run_suite(db_suite, tmp_path)
    assert db_seen.read_text(encoding="utf-8") == _GATE_DSN + "|False"
    # The child had a database and still skipped "for want of one": a FAIL.
    assert db_result.status == "FAIL"
    assert "non-allowlisted skip: DATABASE_URL is not set" in db_result.note

    other, other_seen = _database_suite(g, tmp_path, "hermetic", uses_database=False)
    other_result = g.run_suite(other, tmp_path)
    assert other_seen.read_text(encoding="utf-8") == "|False"
    assert other_result.status == "PASS", other_result.note


def test_pg_slot_count_needs_a_gate_database_parallel_jobs_and_memory(monkeypatch):
    g = _load_runner()
    _clear_gate_database_env(monkeypatch)
    monkeypatch.delenv("LEAF_PG_SLOTS", raising=False)
    gib = 1024 ** 3
    # No gate-owned database: never a pool, whatever the host.
    assert g.resolve_pg_slot_count(8, 64 * gib) == 1
    monkeypatch.setenv("LEAF_GATE_DATABASE_URL", _GATE_DSN)
    assert g.resolve_pg_slot_count(1, 64 * gib) == 1      # serial run
    assert g.resolve_pg_slot_count(8, 64 * gib) == 4      # min(4, jobs // 2)
    assert g.resolve_pg_slot_count(4, 64 * gib) == 2
    assert g.resolve_pg_slot_count(8, 6 * gib) == 2       # one slot per 2 GiB past 2
    assert g.resolve_pg_slot_count(8, 3 * gib) == 1
    assert g.resolve_pg_slot_count(8, None) == 4
    monkeypatch.setenv("LEAF_PG_SLOTS", "3")
    assert g.resolve_pg_slot_count(8, 3 * gib) == 3       # explicit wins over memory
    assert g.resolve_pg_slot_count(2, 64 * gib) == 2      # never above jobs
    for bad in ("0", "5", "two", "-1"):
        monkeypatch.setenv("LEAF_PG_SLOTS", bad)
        assert g.resolve_pg_slot_count(8, 64 * gib) == 1, bad


def test_pg_slot_provisioning_clones_the_template_and_falls_back_to_one_slot(monkeypatch):
    g = _load_runner()
    _clear_gate_database_env(monkeypatch)
    calls: list = []
    reply = {"stdout": "", "code": 0}

    def fake_run(argv, **kwargs):
        calls.append((argv[3:], kwargs["env"].get("LEAF_PG_CLONE_DSN")))
        return subprocess.CompletedProcess(argv, reply["code"], reply["stdout"], "boom")

    monkeypatch.setattr(g.subprocess, "run", fake_run)
    assert g.provision_pg_slots(4) == [] and calls == []  # no gate database
    monkeypatch.setenv("LEAF_GATE_DATABASE_URL", _GATE_DSN)
    assert g.provision_pg_slots(1) == [_GATE_DSN] and calls == []
    base = "postgresql://postgres@127.0.0.1:5432/leaf_gate_fixture"
    names = ["leaf_gate_fixture_s1", "leaf_gate_fixture_s2", "leaf_gate_fixture_s3"]
    reply["stdout"] = json.dumps({"max_connections": 120, "made": names}) + "\n"
    slots = g.provision_pg_slots(4)
    # The DSN travels by environment, never argv; the template is the gate database.
    assert calls == [(["leaf_gate_fixture", *names], _GATE_DSN)]
    assert slots == [base] + [base.rsplit("/", 1)[0] + "/" + n for n in names]
    # max_connections / 30 caps the pool: 60 connections hold two slots.
    reply["stdout"] = json.dumps({"max_connections": 60, "made": names}) + "\n"
    assert g.provision_pg_slots(4) == slots[:2]
    # A failed clone never fails the run: one slot, the original database.
    reply.update(stdout="", code=1)
    assert g.provision_pg_slots(4) == [_GATE_DSN]
    # Only a plain postgresql:// URL with a plain database name is cloned.
    calls.clear()
    for dsn in ("host=127.0.0.1 dbname=leaf_gate", "postgresql://h/Leaf-Gate"):
        monkeypatch.setenv("LEAF_GATE_DATABASE_URL", dsn)
        assert g.provision_pg_slots(4) == [dsn]
    assert calls == []


def test_pg_slots_spread_eligible_suites_and_pin_canonical_producer_checks(
        monkeypatch, tmp_path):
    g = _load_runner()
    pinned = tmp_path / "test_pinned.py"
    pinned.write_text("canonical_ci_pg\n", encoding="utf-8")
    plain = tmp_path / "test_plain.py"
    plain.write_text("pass\n", encoding="utf-8")
    monkeypatch.setattr(g, "_pg_slot_pinned_files", lambda: frozenset({pinned.resolve()}))
    monkeypatch.setattr(g, "_PG_SLOT_BY_SUITE", {})

    def suite(sid, target, **flags):
        return g.Suite(sid, sid, "pytest", tmp_path,
                       [sys.executable, "-m", "pytest", target, "-q"], 1, **flags)

    suites = [suite("heavy", "test_plain.py", uses_database=True),
              suite("light", "test_plain.py", db_gated=True),
              suite("pinned", "test_pinned.py::test_x", uses_database=True),
              suite("whole-dir", ".", uses_database=True),
              suite("free", "test_plain.py")]
    locks = [frozenset({"postgres"})] * 4 + [frozenset()]
    weight = [100.0, 10.0, 50.0, 40.0, 1.0]
    # One slot: nothing changes.
    monkeypatch.setattr(g, "_PG_SLOT_DSNS", [_GATE_DSN])
    assert g.assign_pg_slots(suites, locks, weight) == locks
    assert g._PG_SLOT_BY_SUITE == {}
    clone = _GATE_DSN + "_s1"
    monkeypatch.setattr(g, "_PG_SLOT_DSNS", [_GATE_DSN, clone])
    out = g.assign_pg_slots(suites, locks, weight)
    # pinned and whole-dir (whose directory holds the pinned file) stay on slot 0
    # with 90 s; heavy (100 s) takes the clone, light balances onto slot 0.
    assert out == [frozenset({"postgres-1"}), frozenset({"postgres"}),
                   frozenset({"postgres"}), frozenset({"postgres"}), frozenset()]
    assert g._PG_SLOT_BY_SUITE == {"heavy": clone}

    # run_suite hands the moved suite its clone's DSN and the rest the original.
    _clear_gate_database_env(monkeypatch)
    monkeypatch.setenv("LEAF_GATE_DATABASE_URL", _GATE_DSN)
    monkeypatch.setattr(g, "probe_platform_db", lambda: (True, "REACHABLE", _GATE_DSN))
    moved, moved_seen = _database_suite(g, tmp_path, "heavy")
    stayed, stayed_seen = _database_suite(g, tmp_path, "light")
    g.run_suite(moved, tmp_path)
    g.run_suite(stayed, tmp_path)
    assert moved_seen.read_text(encoding="utf-8") == clone + "|False"
    assert stayed_seen.read_text(encoding="utf-8") == _GATE_DSN + "|False"


def test_required_database_that_is_unreachable_fails_loudly_never_skips(
        monkeypatch, tmp_path):
    g = _load_runner()
    _clear_gate_database_env(monkeypatch)
    refused = "UNREACHABLE: OperationalError: connection refused"
    monkeypatch.setattr(g, "probe_platform_db", lambda: (False, refused, _GATE_DSN))

    # Not required: the db_gated suite keeps its visible suite-level SKIP.
    gated, gated_seen = _database_suite(g, tmp_path, "gated", uses_database=False,
                                        db_gated=True)
    skipped = g.run_suite(gated, tmp_path)
    assert skipped.status == "SKIP" and skipped.skipped_by_gate == "db_gated"

    monkeypatch.setenv("LEAF_GATE_REQUIRE_DATABASE", "1")
    for sid, flags in (("required-user", {}),
                       ("required-gated", {"uses_database": False, "db_gated": True})):
        suite, seen = _database_suite(g, tmp_path, sid, **flags)
        result = g.run_suite(suite, tmp_path)
        assert result.status == "FAIL", sid
        assert "LEAF_GATE_REQUIRE_DATABASE=1" in result.note and refused in result.note
        assert not result.skipped_by_gate
        assert not seen.exists(), "an unreachable required database must not spawn the suite"
        log_text = (tmp_path / f"{sid}.log").read_text(encoding="utf-8")
        assert "[DATABASE REQUIRED]" in log_text
    assert not gated_seen.exists()


_PLATFORM_DB_VARS = ("DATABASE_URL", "OVERLAY_PG_URL", "ANNOTATION_PG_URL")


def _platform_suite_recorder(g, tmp_path):
    """The real platform Suite row, its argv swapped for a child that records
    which of the three PostgreSQL variables it was handed."""
    from dataclasses import replace
    seen = tmp_path / "platform.seen"
    code = (
        "import json, os, pathlib\n"
        f"pathlib.Path({str(seen)!r}).write_text(json.dumps({{name: os.environ.get(name)"
        f" for name in {_PLATFORM_DB_VARS!r}}}), encoding='utf-8')\n"
        "print('1 passed in 0.01s')\n"
    )
    platform = {suite.id: suite for suite in g.build_suites()}["platform"]
    assert not platform.db_deferred, "the platform suite's PostgreSQL proof must run"
    return replace(platform, cwd=SCRIPTS, argv=[sys.executable, "-c", code],
                   expected=1), seen


def test_platform_suite_gets_all_three_database_urls_only_with_a_gate_dsn(
        monkeypatch, tmp_path):
    g = _load_runner()
    _clear_gate_database_env(monkeypatch)
    for name in ("OVERLAY_PG_URL", "ANNOTATION_PG_URL"):
        monkeypatch.delenv(name, raising=False)

    # Gate DSN present and reachable: the child sees it under all three names.
    monkeypatch.setenv("LEAF_GATE_DATABASE_URL", _GATE_DSN)
    monkeypatch.setattr(g, "probe_platform_db", lambda: (True, "REACHABLE", _GATE_DSN))
    suite, seen = _platform_suite_recorder(g, tmp_path)
    result = g.run_suite(suite, tmp_path)
    assert result.status == "PASS", result.note
    assert json.loads(seen.read_text(encoding="utf-8")) == dict.fromkeys(
        _PLATFORM_DB_VARS, _GATE_DSN)

    # No gate DSN: nothing is injected and no child receives any of them.
    seen.unlink()
    _clear_gate_database_env(monkeypatch)
    monkeypatch.setattr(g, "probe_platform_db", lambda: (False, "NO_DSN", ""))
    result = g.run_suite(suite, tmp_path)
    assert result.status == "SKIP" and result.skipped_by_gate == "db_gated"
    assert not seen.exists()

    # A database-less child of the same suite shape is handed none of the three.
    from dataclasses import replace
    hermetic = replace(suite, db_gated=False)
    result = g.run_suite(hermetic, tmp_path)
    assert result.status == "PASS", result.note
    assert json.loads(seen.read_text(encoding="utf-8")) == dict.fromkeys(
        _PLATFORM_DB_VARS)


def _migration_fixture(g, monkeypatch, tmp_path, *, migrate_result, jobs=1):
    """main() over two database suites and one hermetic suite, with a fake
    subprocess that only answers the migration child. Returns the event list
    (migrations and suite starts, in order), the migration calls, and argv."""
    suites = [
        g.Suite("db-one", "db one", "pytest", SCRIPTS, [sys.executable, "-c", "pass"], 1,
                uses_database=True),
        g.Suite("db-two", "db two", "pytest", SCRIPTS, [sys.executable, "-c", "pass"], 1,
                db_gated=True),
        g.Suite("hermetic", "hermetic", "pytest", SCRIPTS, [sys.executable, "-c", "pass"], 1),
    ]
    events: list = []
    migrations: list = []

    def fake_run(argv, **kwargs):
        if len(argv) >= 3 and argv[2] == g._MIGRATE:
            events.append("migrate")
            migrations.append({"argv": argv, **kwargs})
            if isinstance(migrate_result, BaseException):
                raise migrate_result
            return migrate_result
        raise AssertionError(f"unexpected child: {argv!r}")

    def fake_suite(suite, log_dir, attempt, **_kw):
        events.append(suite.id)
        return g.Result(suite, "PASS", "ok", 0.01)

    monkeypatch.setattr(g, "build_suites", lambda: suites)
    monkeypatch.setattr(g.subprocess, "run", fake_run)
    monkeypatch.setattr(g, "run_suite_guarded", fake_suite)
    monkeypatch.setattr(g, "record_attempt", lambda *a, **kw: None)
    monkeypatch.setattr(sys, "argv", ["run-all-gates.py", "--jobs", str(jobs),
                                      "--log-dir", str(tmp_path / "logs")])
    return events, migrations


@pytest.mark.parametrize("jobs", [1, 2])
def test_gate_database_is_migrated_once_before_any_suite_runs(
        monkeypatch, tmp_path, capsys, jobs):
    g = _load_runner()
    _clear_gate_database_env(monkeypatch)
    monkeypatch.setenv("LEAF_GATE_DATABASE_URL", _GATE_DSN)

    def must_not_probe():
        raise AssertionError("an explicit gate DSN is migrated without a probe")

    monkeypatch.setattr(g, "probe_platform_db", must_not_probe)
    ok = subprocess.CompletedProcess(["python"], 0, "MIGRATED\n", "")
    events, migrations = _migration_fixture(g, monkeypatch, tmp_path,
                                            migrate_result=ok, jobs=jobs)

    assert g.main() == 0
    assert len(migrations) == 1, "the gate migrates exactly once per run"
    assert events[0] == "migrate"
    assert sorted(events[1:]) == ["db-one", "db-two", "hermetic"]
    call = migrations[0]
    assert call["env"]["DATABASE_URL"] == _GATE_DSN
    assert "LEAF_GATE_DATABASE_URL" not in call["env"]
    # Out of the repo root, so the stdlib-shadowing platform/ cannot leak in.
    assert Path(call["cwd"]) == g.REPO_PARENT
    assert Path(call["argv"][3]) == g.REPO / "platform"
    assert call["timeout"] == g.MIGRATE_TIMEOUT_S
    assert "platform migrations applied once in" in capsys.readouterr().out


def test_migration_child_uses_the_platform_fixture_mechanism():
    g = _load_runner()
    assert '"leaf_platform"' in g._MIGRATE
    assert "spec_from_file_location" in g._MIGRATE
    assert "db.apply_migration()" in g._MIGRATE


def test_no_gate_database_means_no_migration(monkeypatch, tmp_path, capsys):
    g = _load_runner()
    _clear_gate_database_env(monkeypatch)
    # An ambient developer DSN is not the gate's database: never migrated.
    monkeypatch.setenv("DATABASE_URL", "postgresql://ambient/db")

    def must_not_probe():
        raise AssertionError("no gate database requested, so no probe")

    monkeypatch.setattr(g, "probe_platform_db", must_not_probe)
    events, migrations = _migration_fixture(
        g, monkeypatch, tmp_path,
        migrate_result=AssertionError("a DB-less gate must not migrate"))

    assert g.main() == 0
    assert migrations == []
    assert "migrate" not in events
    assert "platform migrations applied" not in capsys.readouterr().out


def test_required_database_migrates_only_what_the_probe_reaches(monkeypatch):
    g = _load_runner()
    _clear_gate_database_env(monkeypatch)
    monkeypatch.setenv("LEAF_GATE_REQUIRE_DATABASE", "1")
    db_suite = g.Suite("db", "db", "pytest", SCRIPTS, [sys.executable, "-c", "pass"], 1,
                       uses_database=True)
    calls: list = []

    def fake_run(argv, **kwargs):
        calls.append(kwargs["env"]["DATABASE_URL"])
        return subprocess.CompletedProcess(argv, 0, "MIGRATED\n", "")

    monkeypatch.setattr(g.subprocess, "run", fake_run)
    # Unreachable: left to run_suite's per-suite FAIL rows, nothing migrated.
    monkeypatch.setattr(g, "probe_platform_db",
                        lambda: (False, "UNREACHABLE: refused", _GATE_DSN))
    assert g.migrate_gate_database([db_suite]) is None
    assert calls == []
    # Reachable: the probe's DSN is migrated once.
    monkeypatch.setattr(g, "probe_platform_db", lambda: (True, "REACHABLE", _GATE_DSN))
    assert g.migrate_gate_database([db_suite]) is None
    assert calls == [_GATE_DSN]
    # No selected suite touches a database: nothing to migrate.
    hermetic = g.Suite("h", "h", "pytest", SCRIPTS, [sys.executable, "-c", "pass"], 1)
    assert g.migrate_gate_database([hermetic]) is None
    assert calls == [_GATE_DSN]


def test_failed_migration_fails_the_run_before_any_suite(monkeypatch, tmp_path, capsys):
    g = _load_runner()
    _clear_gate_database_env(monkeypatch)
    monkeypatch.setenv("LEAF_GATE_DATABASE_URL", _GATE_DSN)
    boom = ("RuntimeError: platform PostgreSQL schema is incomplete: "
            "campaign_developer_allocations")
    failed = subprocess.CompletedProcess(["python"], 1, "", f"Traceback\n{boom}\n")
    events, migrations = _migration_fixture(g, monkeypatch, tmp_path,
                                            migrate_result=failed)

    assert g.main() == 1
    assert events == ["migrate"], "no suite may start against a half-migrated database"
    out = capsys.readouterr().out
    assert "gate database migration failed (exit 1" in out
    assert boom in out, "the child's own output is surfaced"
    assert "nothing ran" in out


def test_migration_timeout_or_spawn_error_fails_loudly(monkeypatch):
    g = _load_runner()
    _clear_gate_database_env(monkeypatch)
    monkeypatch.setenv("LEAF_GATE_DATABASE_URL", _GATE_DSN)
    db_suite = g.Suite("db", "db", "pytest", SCRIPTS, [sys.executable, "-c", "pass"], 1,
                       uses_database=True)

    def timed_out(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output="applying 0042")

    monkeypatch.setattr(g.subprocess, "run", timed_out)
    problem = g.migrate_gate_database([db_suite])
    assert problem and "timed out" in problem and "applying 0042" in problem

    def no_spawn(argv, **kwargs):
        raise OSError("no interpreter")

    monkeypatch.setattr(g.subprocess, "run", no_spawn)
    problem = g.migrate_gate_database([db_suite])
    assert problem and "could not start" in problem and "no interpreter" in problem


def test_parse_pytest_reports_xfailed_and_xpassed():
    g = _load_runner()
    counts = g.parse_pytest("5 passed, 1 xfailed, 2 xpassed in 0.01s")

    assert counts["passed"] == 5
    assert counts["xfailed"] == 1
    assert counts["xpassed"] == 2
    assert counts["got"] == 8
    for output in ("5 passed in 0.01s", "no tests ran in 0.01s"):
        counts = g.parse_pytest(output)
        assert counts["xfailed"] == 0
        assert counts["xpassed"] == 0


def test_xfailed_does_not_fill_the_executed_floor(tmp_path):
    g = _load_runner()
    output = "5 passed, 1 xfailed in 0.01s"
    for expected, status in ((6, "FAIL"), (5, "PASS")):
        suite = g.Suite(
            "xfail-floor", "xfail floor", "pytest", SCRIPTS,
            [sys.executable, "-c", f"print({output!r})"], expected,
        )

        result = g.run_suite(suite, tmp_path)

        assert result.status == status
        if expected == 6:
            assert "executed-count regression: expected >= 6, got 5" in result.note


def test_xpassed_counts_as_executed(tmp_path):
    g = _load_runner()
    output = "5 passed, 1 xpassed in 0.01s"
    suite = g.Suite(
        "xpass-floor", "xpass floor", "pytest", SCRIPTS,
        [sys.executable, "-c", f"print({output!r})"], 6,
    )

    result = g.run_suite(suite, tmp_path)

    assert result.status == "PASS"


def test_all_xfailed_suite_fails_with_no_coverage(tmp_path):
    g = _load_runner()
    output = "3 xfailed in 0.01s"
    suite = g.Suite(
        "all-xfail", "all xfail", "pytest", SCRIPTS,
        [sys.executable, "-c", f"print({output!r})"], None,
    )

    result = g.run_suite(suite, tmp_path)

    assert result.status == "FAIL"
    assert "no executed test: 0 skipped, 3 xfailed" in result.note


def test_executed_count_excludes_xfailed():
    g = _load_runner()
    suite = g.Suite("xfail-count", "xfail count", "pytest", SCRIPTS, [], None)
    result = g.Result(
        suite, "PASS", "8", 0.0,
        counts={"got": 8, "skipped": 1, "xfailed": 2},
    )
    assert g.executed_count(result) == 5
    result = g.Result(
        suite, "PASS", "4", 0.0, counts={"got": 4, "skipped": 1},
    )
    assert g.executed_count(result) == 3


def test_vitest_verdict_unchanged_without_xfailed():
    g = _load_runner()
    assert g.coverage_verdict(
        {"got": 4, "skipped": 1, "passed": 3, "failed": 0}, 3, True, "",
    ) == (True, "")


def test_selected_script_environment_skip_is_a_failure(tmp_path):
    g = _load_runner()
    suite = g.Suite(
        "required-smoke", "required smoke", "script", SCRIPTS,
        [sys.executable, "-c", "print('SKIP no runtime'); raise SystemExit(3)"], None,
    )

    result = g.run_suite(suite, tmp_path)

    assert result.status == "FAIL"
    assert result.got == "err"


@pytest.fixture
def queued_launcher(tmp_path, monkeypatch):
    """Real child exits, with a clock owned by the fixture rather than host uptime."""
    g = _load_runner()
    clock = {"now": 1000.0}
    sleeps = []
    counter = tmp_path / "launcher-attempts.txt"
    launcher = tmp_path / "queued_launcher.py"
    real_run = subprocess.run

    def sleep(seconds):
        sleeps.append(seconds)
        clock["now"] += seconds

    def timed_run(argv, **kwargs):
        result = real_run(argv, **kwargs)
        if str(launcher) in argv:
            clock["now"] += 2.0
        return result

    monkeypatch.setattr(g, "time", SimpleNamespace(
        perf_counter=lambda: clock["now"], sleep=sleep, strftime=time.strftime))
    monkeypatch.setattr(g.subprocess, "run", timed_run)

    def configure(queued_attempts, exit_code=0):
        launcher.write_text(
            "import sys\nfrom pathlib import Path\n"
            f"counter = Path({str(counter)!r})\n"
            "attempt = int(counter.read_text()) + 1 if counter.exists() else 1\n"
            "counter.write_text(str(attempt))\n"
            f"if attempt <= {queued_attempts}:\n"
            "    print('Error: QUEUED: Less than 6 GiB free RAM', file=sys.stderr)\n"
            "    sys.exit(75)\n"
            f"sys.exit({exit_code})\n", encoding="utf-8")
        suite = g.Suite("queued-walk", "queued walk", "script", SCRIPTS,
                        [sys.executable, str(launcher)], None)
        monkeypatch.setattr(g, "build_suites", lambda: [suite])
        return SimpleNamespace(g=g, suite=suite, sleeps=sleeps, counter=counter)

    return configure


@pytest.mark.parametrize("jobs", [1, 2])
@pytest.mark.parametrize("queued_attempts", [1, 2])
def test_queued_launcher_recovers_without_spending_generic_retries(
        queued_launcher, tmp_path, monkeypatch, capsys, jobs, queued_attempts):
    case = queued_launcher(queued_attempts)
    result_file = tmp_path / "result.json"
    rc, output = _jobs_main(case.g, monkeypatch, capsys, tmp_path,
        ["--jobs", str(jobs), "--retry", "0", "--result-json", str(result_file)])

    row = json.loads(result_file.read_text(encoding="utf-8"))["results"][0]
    assert rc == 0 and row["status"] == "PASS"
    assert row["attempts"] == queued_attempts + 1
    assert case.counter.read_text() == str(queued_attempts + 1)
    assert case.sleeps == [15.0, 30.0][:queued_attempts]
    assert row["queued_seconds"] == sum(case.sleeps)
    assert row["seconds"] == 2.0 * (queued_attempts + 1), "exclude queue waits"
    assert "flaked" not in row["note"]
    attempts = [json.loads(line) for line in
                (tmp_path / "attempts" / "queued-walk.jsonl").read_text().splitlines()]
    assert [row["attempt"] for row in attempts] == list(range(1, queued_attempts + 2))
    assert [row["status"] for row in attempts] == ["QUEUED"] * queued_attempts + ["PASS"]
    assert [row["seconds"] for row in attempts] == [2.0] * (queued_attempts + 1)
    assert all(row["note"] == "queued: Less than 6 GiB free RAM"
               for row in attempts[:queued_attempts])
    assert all((tmp_path / row["log_path"]).is_file() for row in attempts)
    assert len([line for line in output.splitlines()
                if line.startswith("GATE_QUEUED ")]) == queued_attempts


@pytest.mark.parametrize("jobs", [1, 2])
def test_queued_launcher_budget_exhaustion_fails_without_generic_restart(
        queued_launcher, tmp_path, monkeypatch, capsys, jobs):
    case = queued_launcher(100)
    result_file = tmp_path / "result.json"
    rc, output = _jobs_main(case.g, monkeypatch, capsys, tmp_path,
        ["--jobs", str(jobs), "--retry", "3", "--result-json", str(result_file)])

    row = json.loads(result_file.read_text(encoding="utf-8"))["results"][0]
    assert rc == 1 and row["status"] == "FAIL"
    assert row["attempts"] == 11 and case.counter.read_text() == "11"
    assert case.sleeps == [15.0, 30.0] + [60.0] * 8 + [53.0]
    assert row["queued_seconds"] == 578.0 and row["seconds"] == 22.0
    assert row["note"] == (
        "queued: Less than 6 GiB free RAM after 11 attempts over 600.0 s")
    assert "GATE_QUEUED id=queued-walk attempts=11 seconds=578.0" in output.splitlines()
    assert "LEAF_EVENT" not in output
    attempts = [json.loads(line) for line in
                (tmp_path / "attempts" / "queued-walk.jsonl").read_text().splitlines()]
    assert [row["attempt"] for row in attempts] == list(range(1, 12))
    assert all(row["status"] == "QUEUED" and row["note"].startswith("queued:")
               for row in attempts)


@pytest.mark.parametrize("jobs", [1, 2])
def test_nonqueued_exit_one_keeps_single_attempt_failure(
        queued_launcher, tmp_path, monkeypatch, capsys, jobs):
    case = queued_launcher(0, exit_code=1)
    result_file = tmp_path / "result.json"
    rc, output = _jobs_main(case.g, monkeypatch, capsys, tmp_path,
        ["--jobs", str(jobs), "--retry", "0", "--result-json", str(result_file)])

    row = json.loads(result_file.read_text(encoding="utf-8"))["results"][0]
    assert rc == 1 and row["status"] == "FAIL"
    assert row["attempts"] == 1
    assert row["note"] == (
        "no output (exit 1): child failed to start or was killed externally")
    assert row["seconds"] == 2.0 and row["queued_seconds"] == 0.0
    assert case.counter.read_text() == "1" and case.sleeps == []
    assert "GATE_QUEUED" not in output


# --------------------------------------------------------------------------- #
# npm-audit: registry-outage-tolerant classification (harness-audit-high)
#
# WHY: measured 2026-09-04 on PR #989 (run 33840004101), PR #987 (run
# 33859010815, twice) and PR #1004 (run 33855837981) — the advisory-bulk
# registry endpoint answered 503, npm's own internal retry loop turned that
# into a ~700-840s shard, the runner's generic --retry re-ran it once more
# immediately into the same outage, and a real dependency-tree question came
# back red for an unrelated external outage. These pin the fixed contract: a
# real advisory report still FAILS the shard exactly as before, but a
# registry/transport error is UNAVAILABLE, retried with bounded backoff
# entirely inside run_suite(), and never counted as a failed gate.
# --------------------------------------------------------------------------- #
def _fake_npm_script(tmp_path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def test_npm_audit_clean_exit_zero_passes_without_retry(tmp_path, monkeypatch):
    g = _load_runner()
    sleeps: list = []
    monkeypatch.setattr(g.time, "sleep", lambda s: sleeps.append(s))
    fake = _fake_npm_script(tmp_path, "fake_npm_clean.py",
        "import json, sys\n"
        "print(json.dumps({'vulnerabilities': {}, "
        "'metadata': {'vulnerabilities': {'high': 0}}}))\n"
        "sys.exit(0)\n")
    suite = g.Suite("npm-audit-clean", "npm audit clean", "npm-audit", SCRIPTS,
                    [sys.executable, str(fake)], None)

    result = g.run_suite(suite, tmp_path)

    assert result.status == "PASS"
    assert sleeps == []


def test_npm_audit_real_advisory_report_fails_without_retry(tmp_path, monkeypatch):
    """A real finding must never be retried away or reclassified: it fails on
    the FIRST attempt, same as a plain non-zero exit did before this fix."""
    g = _load_runner()
    sleeps: list = []
    monkeypatch.setattr(g.time, "sleep", lambda s: sleeps.append(s))
    fake = _fake_npm_script(tmp_path, "fake_npm_vuln.py",
        "import json, sys\n"
        "print(json.dumps({'vulnerabilities': {'left-pad': {'severity': 'high'}}, "
        "'metadata': {'vulnerabilities': {'high': 2}}}))\n"
        "sys.exit(1)\n")
    suite = g.Suite("npm-audit-vuln", "npm audit vuln", "npm-audit", SCRIPTS,
                    [sys.executable, str(fake)], None)

    result = g.run_suite(suite, tmp_path)

    assert result.status == "FAIL"
    assert "real advisory report" in result.note
    assert sleeps == []


def test_npm_audit_real_advisory_report_counts_only_at_or_above_the_configured_level():
    """round-1 nit 5: metadata.vulnerabilities.total is ALL severities, but
    this suite's argv hardcodes --audit-level=high, so the count that answers
    'did this cross the gate's own threshold' is high+critical, never the
    all-severities total -- a low/moderate-only report exiting non-zero for
    some other reason must never read as if it broke a threshold it did not
    reach."""
    import json as _json
    g = _load_runner()
    status, note = g._classify_npm_audit(
        1, _json.dumps({"vulnerabilities": {"a": {"severity": "low"}}}), "", False)
    assert status == "FAIL" and "real advisory report" in note

    status, note = g._classify_npm_audit(
        1, _json.dumps({
            "vulnerabilities": {"a": {"severity": "low"}, "b": {"severity": "high"}},
            "metadata": {"vulnerabilities": {"low": 1, "high": 1, "total": 2}},
        }), "", False)
    assert status == "FAIL"
    assert "1 advisories at/above high (2 total across all severities)" in note


@pytest.fixture
def picomatch_audit_report_and_lock():
    report = {
        "vulnerabilities": {
            "picomatch": {"severity": "high", "via": [{
                "severity": "high",
                "url": "https://github.com/advisories/GHSA-fc5q-39xc-vjpf",
            }]},
            "fdir": {"severity": "high", "via": ["picomatch"]},
            "tinyglobby": {"severity": "high", "via": ["fdir", "picomatch"]},
            "vite": {"severity": "high", "via": ["tinyglobby"]},
            "vitest": {"severity": "high", "via": ["vite"]},
        },
        "metadata": {"vulnerabilities": {"high": 5, "total": 5}},
    }
    lock = {"packages": {
        f"node_modules/{name}": {"dev": True}
        for name in report["vulnerabilities"]
    }}
    return report, lock


def test_npm_audit_dev_picomatch_exception_passes(picomatch_audit_report_and_lock):
    g = _load_runner()
    report, lock = picomatch_audit_report_and_lock
    status, note = g._classify_npm_audit(
        1, json.dumps(report), "", False, lock=lock, today=g.date(2026, 11, 20))
    assert status == "PASS"
    assert "EXCEPTED" in note and "GHSA-fc5q-39xc-vjpf" in note
    assert "5 high/critical finding(s)" in note and "until 2026-12-01" in note


def test_npm_audit_picomatch_exception_expires(picomatch_audit_report_and_lock):
    g = _load_runner()
    report, lock = picomatch_audit_report_and_lock
    status, _ = g._classify_npm_audit(
        1, json.dumps(report), "", False, lock=lock, today=g.date(2026, 12, 1))
    assert status == "FAIL"


@pytest.mark.parametrize("entry", [{"dev": False}, {}])
@pytest.mark.parametrize("path", ["node_modules/picomatch",
                                  "node_modules/other/node_modules/picomatch"])
def test_npm_audit_picomatch_exception_rejects_production_or_unknown_dev(
        picomatch_audit_report_and_lock, entry, path):
    g = _load_runner()
    report, lock = picomatch_audit_report_and_lock
    lock["packages"][path] = entry
    status, _ = g._classify_npm_audit(
        1, json.dumps(report), "", False, lock=lock, today=g.date(2026, 11, 20))
    assert status == "FAIL"


def test_npm_audit_picomatch_exception_rejects_unrelated_high(picomatch_audit_report_and_lock):
    g = _load_runner()
    report, lock = picomatch_audit_report_and_lock
    report["vulnerabilities"]["other"] = {"severity": "high", "via": [{
        "severity": "high", "url": "https://github.com/advisories/GHSA-xxxx-yyyy-zzzz",
    }]}
    lock["packages"]["node_modules/other"] = {"dev": True}
    status, _ = g._classify_npm_audit(
        1, json.dumps(report), "", False, lock=lock, today=g.date(2026, 11, 20))
    assert status == "FAIL"


def test_npm_audit_picomatch_exception_ignores_moderate_leaf(picomatch_audit_report_and_lock):
    g = _load_runner()
    report, lock = picomatch_audit_report_and_lock
    report["vulnerabilities"]["vite"]["via"].append({
        "severity": "moderate", "url": "https://github.com/advisories/GHSA-8g5g-mxqh-grgj",
    })
    status, note = g._classify_npm_audit(
        1, json.dumps(report), "", False, lock=lock, today=g.date(2026, 11, 20))
    assert status == "PASS" and "EXCEPTED" in note


def test_npm_audit_picomatch_exception_requires_lock(picomatch_audit_report_and_lock):
    g = _load_runner()
    report, _ = picomatch_audit_report_and_lock
    status, _ = g._classify_npm_audit(
        1, json.dumps(report), "", False, lock=None, today=g.date(2026, 11, 20))
    assert status == "FAIL"


def test_npm_audit_picomatch_exception_rejects_leafless_cycle():
    g = _load_runner()
    report = {"vulnerabilities": {
        "a": {"severity": "high", "via": ["b"]},
        "b": {"severity": "high", "via": ["a"]},
    }}
    lock = {"packages": {"node_modules/a": {"dev": True},
                         "node_modules/b": {"dev": True}}}
    status, _ = g._classify_npm_audit(
        1, json.dumps(report), "", False, lock=lock, today=g.date(2026, 11, 20))
    assert status == "FAIL"


@pytest.mark.parametrize("via", [["unknown"], [{"severity": "high"}],
                                 [{"severity": "high", "url": "https://["}]])
def test_npm_audit_picomatch_exception_rejects_unknown_leaves(
        picomatch_audit_report_and_lock, via):
    g = _load_runner()
    report, lock = picomatch_audit_report_and_lock
    report["vulnerabilities"]["picomatch"]["via"] = via
    excepted, note = g._excepted_high_findings(report, lock, g.date(2026, 11, 20))
    assert not excepted and "picomatch" in note


@pytest.mark.parametrize("suite_id,lock_state,expected", [
    ("harness-audit-high", "dev", "PASS"),
    ("another-audit", "dev", "FAIL"),
    ("harness-audit-high", "missing", "FAIL"),
    ("harness-audit-high", "invalid", "FAIL"),
])
def test_npm_audit_exception_runner_scope_and_lock_loading(
        tmp_path, monkeypatch, picomatch_audit_report_and_lock, suite_id, lock_state, expected):
    g = _load_runner()
    report, lock = picomatch_audit_report_and_lock

    class FixedDate(g.date):
        @classmethod
        def today(cls):
            return cls(2026, 11, 20)

    monkeypatch.setattr(g, "date", FixedDate)
    monkeypatch.setattr(g, "_run_npm_audit_attempt",
                        lambda *args, **kwargs: (1, json.dumps(report), "", False, None))
    if lock_state != "missing":
        (tmp_path / "package-lock.json").write_text(
            json.dumps(lock) if lock_state == "dev" else "invalid JSON", encoding="utf-8")
    suite = g.Suite(suite_id, "audit stub", "npm-audit", tmp_path, ["npm"], None)
    result = g.run_npm_audit_suite(suite, tmp_path / "audit.log")
    assert result.status == expected
    assert ("EXCEPTED" in result.note) == (expected == "PASS")


def test_npm_audit_bare_5xx_digit_in_unrelated_text_does_not_mask_a_real_failure():
    """The exact repro that caught round-1 blocker 1: a whole-blob
    `re.search(r'\\b5\\d\\d\\b')` classified ANY bare 500-599 number as a
    registry outage, so a corrupt lockfile's EJSONPARSE byte offset, or an
    unrelated package version, silently became UNAVAILABLE instead of FAIL.
    Direct classifier calls, not end-to-end, matching the round-1 reviewer's
    own inputs."""
    g = _load_runner()
    status, note = g._classify_npm_audit(
        1, "",
        "npm error code EJSONPARSE\n"
        "npm error Unexpected token } in JSON at position 512 while "
        "parsing package-lock.json",
        False)
    assert status == "FAIL", note
    assert "unrecognized audit failure" in note

    status, note = g._classify_npm_audit(
        1, "",
        "npm warn deprecated foo@1.500.0\n"
        "npm error some completely unrecognized transport failure",
        False)
    assert status == "FAIL", note


def test_npm_audit_classifies_real_5xx_signals_by_line_adjacency():
    """The three real transport shapes _audit_transport_signal recognizes,
    each requiring its number/errno to sit on the marker's OWN line -- never
    a whole-blob search, which is exactly what made the false positive above
    possible."""
    g = _load_runner()
    status, note = g._classify_npm_audit(
        1, "",
        f"npm error request to https://{g.AUDIT_ADVISORY_ENDPOINT} failed, "
        f"reason: 503", False)
    assert status == "UNAVAILABLE" and "HTTP 503" in note

    status, note = g._classify_npm_audit(
        1, "", "npm warn audit Bad Gateway", False)
    assert status == "UNAVAILABLE" and "HTTP 502" in note

    status, note = g._classify_npm_audit(
        1, "", "npm error network ECONNRESET", False)
    assert status == "UNAVAILABLE" and "ECONNRESET" in note

    # The same errno text on a line that is NOT an npm-error line (e.g. a
    # test assertion echoed to stdout) must never count.
    status, note = g._classify_npm_audit(
        1, "", "assertion failed: expected ECONNRESET, got nothing", False)
    assert status == "FAIL", note


def test_npm_audit_recovers_from_two_transient_outages_as_one_row(
        tmp_path, monkeypatch):
    """503 twice, then a clean report: ONE result row, PASS, and the runner's
    own bounded backoff (never npm's ~700s internal retry loop) is what
    crossed the outage."""
    g = _load_runner()
    sleeps: list = []
    monkeypatch.setattr(g.time, "sleep", lambda s: sleeps.append(s))
    counter = tmp_path / "attempts.txt"
    fake = _fake_npm_script(tmp_path, "fake_npm_flaky.py",
        "import json, sys\n"
        "from pathlib import Path\n"
        f"counter = Path(r'{counter}')\n"
        "n = (int(counter.read_text()) if counter.exists() else 0) + 1\n"
        "counter.write_text(str(n))\n"
        "if n <= 2:\n"
        "    print('npm warn audit 503 Service Unavailable', file=sys.stderr)\n"
        "    print('npm error audit endpoint returned an error', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "print(json.dumps({'vulnerabilities': {}, "
        "'metadata': {'vulnerabilities': {'high': 0}}}))\n"
        "sys.exit(0)\n")
    suite = g.Suite("npm-audit-flaky", "npm audit flaky", "npm-audit", SCRIPTS,
                    [sys.executable, str(fake)], None)

    result = g.run_suite(suite, tmp_path)

    assert result.status == "PASS"
    assert "recovered from registry outage on attempt 3" in result.note
    assert sleeps == [20, 60]              # AUDIT_BACKOFF_S, applied twice
    assert counter.read_text() == "3"      # exactly 3 subprocess spawns, not 2x3


def test_npm_audit_three_transient_outages_is_unavailable_not_fail(
        tmp_path, monkeypatch):
    g = _load_runner()
    sleeps: list = []
    monkeypatch.setattr(g.time, "sleep", lambda s: sleeps.append(s))
    fake = _fake_npm_script(tmp_path, "fake_npm_down.py",
        "import sys\n"
        "print('npm warn audit 503 Service Unavailable', file=sys.stderr)\n"
        "print('npm error audit endpoint returned an error', file=sys.stderr)\n"
        "sys.exit(1)\n")
    suite = g.Suite("npm-audit-down", "npm audit down", "npm-audit", SCRIPTS,
                    [sys.executable, str(fake)], None)

    result = g.run_suite(suite, tmp_path)

    assert result.status == "UNAVAILABLE"
    assert result.status != "FAIL"
    assert sleeps == [20, 60]               # bounded: 2 backoffs, 3 attempts, then stop
    assert "NOT PROVEN BY AUDIT: registry unavailable, lockfile unchanged since" \
        in result.note


def test_npm_audit_worst_case_wall_is_bounded_far_below_the_old_outage_cost():
    """The number this whole fix exists to name: 3 attempts x a bounded
    per-attempt timeout, plus the two backoff sleeps, must stay a small
    fraction of the ~1500s two attempts cost before this fix.

    round-1 nit 1: this MUST use AUDIT_SUBPROCESS_TIMEOUT_S, the timeout that
    actually fires (subprocess.run's hard kill), never AUDIT_FETCH_TIMEOUT_S
    (npm's own --fetch-timeout hint, which bounds one HTTP request inside
    npm, not the child process) — the prior version of this assertion named
    a bound (140s) the code did not enforce (the true one was 215s at the
    old 45s subprocess timeout)."""
    g = _load_runner()
    assert g.AUDIT_WORST_CASE_WALL_S == (
        g.AUDIT_MAX_ATTEMPTS * g.AUDIT_SUBPROCESS_TIMEOUT_S + sum(g.AUDIT_BACKOFF_S))
    assert g.AUDIT_WORST_CASE_WALL_S < 500   # ~4x headroom under 1500s / 2 attempts


def test_scoreboard_prints_not_proven_by_audit_line_for_unavailable_result(
        capsys, tmp_path):
    """One annotated row in a long scoreboard is easy to miss (the FLAKED and
    NO COVERAGE lines exist for the same reason) — UNAVAILABLE gets the same
    treatment, and the summary counts it separately from FAIL.

    round-1 blocker 3: the note text this asserts also sits inside the row's
    own NOTE column, so a substring-anywhere-in-stdout check passed even with
    the callout block deleted entirely (confirmed by mutation: 7 passed, 66
    deselected, on the SAME assertion this replaces). The fix counts PRINTED
    LINES whose own stripped text starts with the distinct "NOT PROVEN BY
    AUDIT:" prefix — the row line always starts with the suite label, never
    with that prefix, so only the callout block can produce one, and deleting
    it is a real mutation kill (verified below by literally deleting it)."""
    g = _load_runner()
    suite_a = g.Suite("harness-audit-high", "harness npm audit (high threshold)",
                      "npm-audit", SCRIPTS, [sys.executable, "-c", "pass"], None)
    suite_b = g.Suite("harness-audit-other", "harness npm audit (other)",
                      "npm-audit", SCRIPTS, [sys.executable, "-c", "pass"], None)
    result_a = g.Result(
        suite_a, "UNAVAILABLE", "unavailable", 42.0,
        note=("registry unavailable (HTTP 503): "
              "registry.npmjs.org/-/npm/v1/security/advisories/bulk "
              "after 3 attempts; NOT PROVEN BY AUDIT: registry unavailable, "
              "lockfile unchanged since abc123"),
        counts={})
    result_b = g.Result(
        suite_b, "UNAVAILABLE", "unavailable", 7.0,
        note="registry unavailable (HTTP 502): endpoint after 3 attempts; "
             "lockfile unchanged since def456",
        counts={})

    g.print_scoreboard([result_a, result_b], tmp_path, 49.0)
    out = capsys.readouterr().out

    callout_lines = [ln for ln in out.splitlines()
                     if ln.strip().startswith("NOT PROVEN BY AUDIT:")]
    assert len(callout_lines) == 2, out
    assert "lockfile unchanged since abc123" in callout_lines[0]
    assert "lockfile unchanged since def456" in callout_lines[1]
    assert "0 PASS  0 FAIL  0 SKIP  2 UNAVAILABLE" in out


def test_scoreboard_note_column_truncates_a_very_long_note_but_keeps_it_in_the_callout(
        capsys, tmp_path):
    """round-1 nit 4: an untruncated NOTE column let one UNAVAILABLE row's
    ~250-character note stretch the whole table's '='*len(line) rule to
    match. The column truncates; the callout line below the table (asserted
    separately above) still carries the note in full, so nothing is lost."""
    g = _load_runner()
    suite = g.Suite("harness-audit-high", "harness npm audit (high threshold)",
                    "npm-audit", SCRIPTS, [sys.executable, "-c", "pass"], None)
    long_note = "x" * 250
    result = g.Result(suite, "UNAVAILABLE", "unavailable", 1.0,
                      note=long_note, counts={})

    g.print_scoreboard([result], tmp_path, 1.0)
    out = capsys.readouterr().out

    assert all(len(ln) < 200 for ln in out.splitlines()
              if not ln.strip().startswith("NOT PROVEN BY AUDIT:")), out
    assert long_note not in out.split("NOT PROVEN BY AUDIT:")[0]  # truncated in the table
    assert long_note in out                                        # but present in the callout


def _shard_stub_suites_with_audit(g):
    """_shard_stub_suites plus one kind='npm-audit' stub whose cwd is the
    REAL harness/ directory — so _lockfile_blob_sha resolves an actual git
    blob in THIS repo rather than needing a scratch checkout, letting the
    transitivity tests compare 'the current value' against 'a recorded
    value' without caring what that value actually is."""
    return _shard_stub_suites(g) + [
        g.Suite("stub-audit", "stub audit", "npm-audit", g.HARNESS,
                [sys.executable, "-c", "pass"], None)]


def test_verifier_refuses_unavailable_on_a_non_audit_suite(
        tmp_path, monkeypatch, capsys):
    """UNAVAILABLE is legitimate ONLY for a kind='npm-audit' suite — it is
    what run_npm_audit_suite alone ever produces, for a registry/transport
    outage, never a lockfile finding. A shard reporting it for any other
    suite kind is corrupt, not a legitimate audit outage, so it must be named
    as shard-set corruption rather than silently entering the transitivity
    path (this replaces the round-1 test that treated exactly this shape as
    a free PROVEN — see blocker 2's design change)."""
    g = _load_runner()
    stubs = _shard_stub_suites(g)
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    _write_shard_files(g, stubs, tmp_path, statuses={"stub-alpha": "UNAVAILABLE"})

    rc = g.verify_shard_results(tmp_path)
    out = capsys.readouterr().out

    assert rc == 1, out
    assert "not an npm-audit suite" in out
    assert "unrecognized status" not in out


def test_verifier_unavailable_audit_suite_fails_closed_with_no_prior_proof(
        tmp_path, monkeypatch, capsys):
    """round-1 blocker 2: UNAVAILABLE must never become a reusable green
    proof by itself. With no prior_proofs_dir at all, and with one that
    exists but holds no matching candidate, the fan-in must FAIL — never the
    bare PROVEN line — while still recognizing UNAVAILABLE as a legitimate,
    non-corrupt status (not 'unrecognized status', not 'FAILED suites')."""
    g = _load_runner()
    stubs = _shard_stub_suites_with_audit(g)
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    _write_shard_files(g, stubs, tmp_path, statuses={"stub-audit": "UNAVAILABLE"})

    rc = g.verify_shard_results(tmp_path)   # prior_proofs_dir omitted
    out = capsys.readouterr().out

    assert rc == 1, out
    assert "unrecognized status" not in out
    assert "FAILED suites" not in out
    assert "PROVEN: every suite" not in out
    assert "NOT PROVEN BY AUDIT: stub-audit unavailable" in out
    assert "no prior gate-proof artifact" in out

    empty_dir = tmp_path / "empty-prior-proofs"
    empty_dir.mkdir()
    rc = g.verify_shard_results(tmp_path, prior_proofs_dir=empty_dir)
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "no prior gate-proof artifact" in out


def test_verifier_proves_via_lockfile_transitivity_with_a_matching_prior_proof(
        tmp_path, monkeypatch, capsys):
    """The one legitimate way an UNAVAILABLE audit still exits 0: the newest
    prior proof under prior_proofs_dir shows the EXACT SAME lockfile bytes
    (git blob sha, not commit sha — the whole point is a byte-identical
    lockfile on a DIFFERENT tree) already passed audit."""
    import json as _json
    g = _load_runner()
    stubs = _shard_stub_suites_with_audit(g)
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    _write_shard_files(g, stubs, tmp_path, statuses={"stub-audit": "UNAVAILABLE"})
    current_sha = g._lockfile_blob_sha(g.HARNESS)
    assert current_sha, "sanity: harness/package-lock.json must be a real git blob"

    prior_dir = tmp_path / "prior-proofs"
    prior_dir.mkdir()
    (prior_dir / "40001.json").write_text(_json.dumps({
        "schema": g.GATE_PROOF_SCHEMA, "kind": g.GATE_PROOF_KIND,
        "tree": "a" * 40, "head_sha": "b" * 40,
        "catalog_fingerprint": "f" * 64, "total_suites": 1,
        "audit_suites": [{"id": "stub-audit", "status": "PASS",
                          "lockfile_blob_sha": current_sha}],
        "source": {},
    }), encoding="utf-8")

    rc = g.verify_shard_results(tmp_path, prior_proofs_dir=prior_dir)
    out = capsys.readouterr().out

    assert rc == 0, out
    assert "PROVEN: every suite" not in out
    assert "NOT PROVEN BY AUDIT: stub-audit unavailable" in out
    assert "transitivity holds" in out


def test_verifier_fails_transitivity_when_prior_proof_blob_sha_differs(
        tmp_path, monkeypatch, capsys):
    """A prior proof that PASSED the audit on DIFFERENT lockfile bytes must
    never satisfy transitivity — the whole premise is byte-identical input,
    never 'some earlier audit passed at some point.'"""
    import json as _json
    g = _load_runner()
    stubs = _shard_stub_suites_with_audit(g)
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    _write_shard_files(g, stubs, tmp_path, statuses={"stub-audit": "UNAVAILABLE"})

    prior_dir = tmp_path / "prior-proofs"
    prior_dir.mkdir()
    (prior_dir / "40001.json").write_text(_json.dumps({
        "schema": g.GATE_PROOF_SCHEMA, "kind": g.GATE_PROOF_KIND,
        "tree": "a" * 40, "head_sha": "b" * 40,
        "catalog_fingerprint": "f" * 64, "total_suites": 1,
        "audit_suites": [{"id": "stub-audit", "status": "PASS",
                          "lockfile_blob_sha": "0" * 40}],
        "source": {},
    }), encoding="utf-8")

    rc = g.verify_shard_results(tmp_path, prior_proofs_dir=prior_dir)
    out = capsys.readouterr().out

    assert rc == 1, out
    assert "transitivity failed" in out
    assert "lockfile blob" in out


def test_lockfile_blob_sha_is_the_real_git_blob_or_empty_when_absent(tmp_path):
    """_lockfile_blob_sha reads the exact-bytes git BLOB hash (distinct from
    _cheap_lockfile_sha's COMMIT hash above it), matching `git rev-parse` from
    the real checkout, and returns '' — never a placeholder like 'unknown' —
    when there is nothing to hash, so two failures can never compare equal."""
    g = _load_runner()
    want = subprocess.run(
        ["git", "-C", str(g.HARNESS), "rev-parse", "HEAD:./package-lock.json"],
        capture_output=True, text=True, timeout=10, check=True,
        encoding="utf-8", errors="replace").stdout.strip()

    assert g._lockfile_blob_sha(g.HARNESS) == want
    assert g._HEX40.fullmatch(want)
    assert g._lockfile_blob_sha(tmp_path) == ""


def test_vitest_skip_fails_gate(tmp_path):
    g = _load_runner()
    output = (
        "test/unexpected.test.ts (2 tests | 1 skipped)\n"
        "Tests 1 passed | 1 skipped\n"
    )
    suite = g.Suite(
        "vitest-skip", "vitest skip", "vitest", SCRIPTS,
        [sys.executable, "-c", f"print({output!r})"], 1,
    )

    result = g.run_suite(suite, tmp_path)

    assert result.status == "FAIL"
    assert "non-allowlisted vitest skip" in result.note


def test_exact_vitest_file_and_skip_count_allowlist_passes(tmp_path):
    g = _load_runner()
    output = (
        "test/postgres.test.ts (5 tests | 4 skipped)\n"
        "Tests 1 passed | 4 skipped\n"
    )
    suite = g.Suite(
        "vitest-known-skip", "vitest known skip", "vitest", SCRIPTS,
        [sys.executable, "-c", f"print({output!r})"], 1,
        allowed_vitest_skips=(("test/postgres.test.ts", 4),),
    )

    result = g.run_suite(suite, tmp_path)

    assert result.status == "PASS"


@pytest.mark.parametrize(("path", "skipped", "status"), (
    ("src/cad/engineBatchAtomic.test.js", 12, "PASS"),
    ("src/cad/engineBatchAtomic.test.js", 13, "PASS"),
    ("src/cad/engineBatchAtomic.test.js", 14, "FAIL"),
    ("src/cad/solarLifecycleReplay.test.jsx", 4, "PASS"),
    ("src/cad/solarLifecycleReplay.test.jsx", 5, "FAIL"),
    ("src/cad/unexpected.test.js", 13, "FAIL"),
))
def test_known_native_vitest_skip_counts_are_exact(tmp_path, path, skipped, status):
    g = _load_runner()
    output = (
        f"{path} ({skipped + 1} tests | {skipped} skipped)\n"
        f"Tests 1 passed | {skipped} skipped\n"
    )
    suite = g.Suite(
        "vitest-native-skip", "vitest native skip", "vitest", SCRIPTS,
        [sys.executable, "-c", f"print({output!r})"], 1,
        allowed_vitest_skips=(
            ("src/cad/engineBatchAtomic.test.js", 12),
            ("src/cad/engineBatchAtomic.test.js", 13),
            ("src/cad/solarLifecycleReplay.test.jsx", 4),
        ),
    )

    result = g.run_suite(suite, tmp_path)

    assert result.status == status
    if status == "FAIL":
        assert "non-allowlisted vitest skip" in result.note


def test_all_skipped_vitest_suite_fails_even_when_every_skip_is_allowlisted(tmp_path):
    """The pytest-path twin of this rule shipped first and the vitest path kept
    the hole: parse_vitest reports `got` as passed+failed+skipped, so a suite
    whose every test skipped still cleared its floor and reported PASS. Both
    paths now share coverage_verdict, so this cannot regress on one side only.
    """
    g = _load_runner()
    output = (
        "test/postgres.test.ts (4 tests | 4 skipped)\n"
        "Tests 0 passed | 4 skipped\n"
    )
    suite = g.Suite(
        "vitest-all-skip", "vitest all skip", "vitest", SCRIPTS,
        [sys.executable, "-c", f"print({output!r})"], 1,
        allowed_vitest_skips=(("test/postgres.test.ts", 4),),
    )

    result = g.run_suite(suite, tmp_path)

    assert result.status == "FAIL"
    assert "ALL skipped: no coverage" in result.note


def test_vitest_floor_counts_executed_tests_not_skipped_ones(tmp_path):
    """A vitest suite must not buy its way to the floor with skips: 2 executed
    against a floor of 4 is a coverage regression even though got == 5.
    """
    g = _load_runner()
    output = (
        "test/postgres.test.ts (5 tests | 3 skipped)\n"
        "Tests 2 passed | 3 skipped\n"
    )
    suite = g.Suite(
        "vitest-short-floor", "vitest short floor", "vitest", SCRIPTS,
        [sys.executable, "-c", f"print({output!r})"], 4,
        allowed_vitest_skips=(("test/postgres.test.ts", 3),),
    )

    result = g.run_suite(suite, tmp_path)

    assert result.status == "FAIL"
    assert "executed-count regression: expected >= 4, got 2" in result.note


def test_real_pytest_failure_names_the_real_refusal_as_primary_note(tmp_path):
    """A genuine test failure must be readable from the note alone. Leaving it
    blank forces a reader back onto the bare EXP/GOT numbers to explain a red
    row -- but the floor is a skip-adjusted minimum, not an equality, so the
    numbers alone cannot name the real refusal."""
    g = _load_runner()
    output = "1 failed, 1 passed in 0.01s\n"
    suite = g.Suite(
        "pytest-real-fail", "pytest real fail", "pytest", SCRIPTS,
        [sys.executable, "-c", f"print({output!r}); raise SystemExit(1)"], None,
    )

    result = g.run_suite(suite, tmp_path)

    assert result.status == "FAIL"
    assert result.note.startswith("suite FAILED: 1 failed, 0 errors")


def test_real_vitest_failure_names_the_real_refusal_as_primary_note(tmp_path):
    g = _load_runner()
    output = "Tests 1 passed | 1 failed\n"
    suite = g.Suite(
        "vitest-real-fail", "vitest real fail", "vitest", SCRIPTS,
        [sys.executable, "-c", f"print({output!r}); raise SystemExit(1)"], None,
    )

    result = g.run_suite(suite, tmp_path)

    assert result.status == "FAIL"
    assert result.note.startswith("suite FAILED: 1 failed")


def test_scoreboard_floor_column_renders_as_a_minimum_not_an_equality(
        capsys, tmp_path):
    """EXP must read '>=N', and GOT must be the same skip-adjusted executed
    count the floor is actually checked against. Printing the raw got (5) next
    to the floor (4) would misread as floor-satisfied (5 >= 4) even though the
    suite FAILED the floor on its executed count of 2 -- the exact
    executed-count-as-EXP/GOT-equality bug this card exists to close."""
    g = _load_runner()
    suite = g.Suite("vitest-short-floor", "vitest short floor", "vitest",
                    SCRIPTS, [sys.executable, "-c", "pass"], 4)
    counts = {"passed": 2, "failed": 0, "skipped": 3, "got": 5}
    result = g.Result(suite, "FAIL", "5", 1.0,
                      note="executed-count regression: expected >= 4, got 2",
                      counts=counts)

    g.print_scoreboard([result], tmp_path, 1.0)

    out = capsys.readouterr().out
    line = [ln for ln in out.splitlines() if "vitest short floor" in ln][0]
    normalized = " ".join(line.split())
    assert ">=4 2 FAIL" in normalized


# --------------------------------------------------------------------------- #
# --only selection
#
# WHY: on 2026-07-25 two independent sessions typed `--only a --only b` against
# the old single-value argparse option. It kept only `b`, ran one suite, and
# printed a truthful-looking `suites: 1 PASS  0 FAIL  0 SKIP`. Nothing errored
# and nothing warned; the falsehood lived entirely in the gap between the
# command typed and the run obtained. Same shape as the skipped-test and
# unregistered-file holes this runner was already hardened against.
# --------------------------------------------------------------------------- #
def _selection_suites(g):
    return [
        g.Suite(sid, sid, "script", SCRIPTS, [sys.executable, "-c", "pass"], None)
        for sid in ("server-backbone", "server-jobs-terminal-mirror-atomic",
                    "platform-static", "gate-runner-selftest")
    ]


def test_repeated_only_unions_instead_of_keeping_only_the_last():
    g = _load_runner()
    selected, dead = g.select_suites(
        _selection_suites(g),
        ["server-backbone", "server-jobs-terminal-mirror-atomic"])

    assert [s.id for s in selected] == ["server-backbone",
                                        "server-jobs-terminal-mirror-atomic"]
    assert dead == []


def test_overlapping_only_substrings_select_each_suite_once():
    g = _load_runner()
    selected, dead = g.select_suites(
        _selection_suites(g), ["server", "server-backbone"])

    assert [s.id for s in selected] == ["server-backbone",
                                        "server-jobs-terminal-mirror-atomic"]
    assert dead == []


def test_only_substring_matching_nothing_is_named_rather_than_absorbed():
    """A dead substring inside a union would re-open the original hole one
    pattern at a time: the surviving patterns still produce a green scoreboard
    for less than was asked for."""
    g = _load_runner()
    selected, dead = g.select_suites(
        _selection_suites(g), ["platform-static", "no-such-suite"])

    assert dead == ["no-such-suite"]
    assert [s.id for s in selected] == ["platform-static"]


def test_selection_description_reads_back_as_the_typed_command():
    g = _load_runner()

    assert g.describe_selection([]) == "all suites (no --only filter)"
    assert g.describe_selection(["server"]) == "--only server"
    assert g.describe_selection(["a", "b"]) == (
        "--only a --only b  (union of 2 substrings)")


def test_scoreboard_echoes_the_selection_that_produced_it(capsys, tmp_path):
    g = _load_runner()
    suite = g.Suite("server-backbone", "server backbone", "pytest", SCRIPTS,
                    [sys.executable, "-c", "pass"], None)

    g.print_scoreboard([g.Result(suite, "PASS", "12", 1.0)], tmp_path, 1.0,
                       "--only server-backbone --only server-jobs  "
                       "(union of 2 substrings)")

    out = capsys.readouterr().out
    assert "filter: --only server-backbone --only server-jobs" in out


def test_main_runs_the_union_and_carries_the_selection_into_both_outputs(
        tmp_path, monkeypatch, capsys):
    """The successful path, wired end to end through main().

    The tests above each hold one piece: select_suites is called directly, and
    the repeated-CLI test exits at the dead-substring guard before any header
    or scoreboard prints. A regression that computed the union correctly but
    stopped forwarding `selection` to either output would slip past all of
    them, which is exactly the class of silence this change exists to close.
    """
    g = _load_runner()
    stubs = _selection_suites(g)
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    ran: list[str] = []

    def fake_run(suite, log_dir, attempt):
        ran.append(suite.id)
        return g.Result(suite, "PASS", "1", 0.0)

    monkeypatch.setattr(g, "run_suite_guarded", fake_run)
    monkeypatch.setattr(sys, "argv", [
        "run-all-gates.py",
        "--only", "server-backbone",
        "--only", "server-jobs-terminal-mirror-atomic",
        "--log-dir", str(tmp_path),
    ])

    rc = g.main()
    out = capsys.readouterr().out

    assert rc == 0
    assert ran == ["server-backbone", "server-jobs-terminal-mirror-atomic"]
    echoed = ("--only server-backbone --only server-jobs-terminal-mirror-atomic"
              "  (union of 2 substrings)  -> 2 of 4 suites")
    assert f"selection: {echoed}" in out      # pre-run header
    assert f"filter: {echoed}" in out         # scoreboard
    assert "suites: 2 PASS  0 FAIL  0 SKIP" in out


def test_cli_accepts_repeated_only_and_reports_every_dead_substring(tmp_path):
    """argparse-level guard the unit tests cannot give: with the old
    single-value `--only`, the first substring was discarded before any
    selection logic ran, so only the second would be named here.
    """
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "run-all-gates.py"),
         "--only", "no-such-suite-alpha", "--only", "no-such-suite-beta",
         "--log-dir", str(tmp_path)],
        cwd=str(REPO), capture_output=True, text=True, timeout=300,
        encoding="utf-8", errors="replace",
    )

    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "no-such-suite-alpha" in proc.stdout
    assert "no-such-suite-beta" in proc.stdout


def test_duplicate_suite_id_is_named_once_in_registration_order():
    """Same id twice is reported once, however many times it repeats, and the
    unique ids around it are not implicated."""
    g = _load_runner()
    suites = _selection_suites(g) + [
        g.Suite("platform-static", "a second platform-static", "script", SCRIPTS,
                [sys.executable, "-c", "pass"], None),
        g.Suite("platform-static", "a third platform-static", "script", SCRIPTS,
                [sys.executable, "-c", "pass"], None),
    ]

    assert g.duplicate_suite_ids(suites) == ["platform-static"]
    assert g.duplicate_suite_ids(_selection_suites(g)) == []


def test_duplicates_are_ordered_by_first_registration_not_by_repeat():
    """Interleaved `alpha, beta, beta, alpha`: alpha is registered first, so it
    is reported first, even though beta's repeat is detected first. One
    duplicated id cannot tell the two orders apart, which is why this case is
    separate from the test above."""
    g = _load_runner()

    def stub(sid):
        return g.Suite(sid, sid, "script", SCRIPTS,
                       [sys.executable, "-c", "pass"], None)

    interleaved = [stub("alpha"), stub("beta"), stub("beta"), stub("alpha")]

    assert g.duplicate_suite_ids(interleaved) == ["alpha", "beta"]


def test_the_real_catalog_registers_every_suite_id_exactly_once():
    """The regression this guard exists for, asserted against the shipped
    catalog rather than a stub: on 2026-07-27 a branch registered
    `server-postgres-authority-inventory` twice, with floors 4 and 6, and one
    test file produced two scoreboard rows -- one drift-flagged, one clean."""
    g = _load_runner()

    assert g.duplicate_suite_ids(g.build_suites()) == []


def test_main_refuses_a_catalog_with_a_duplicate_id_and_runs_nothing(
        tmp_path, monkeypatch, capsys):
    g = _load_runner()
    stubs = _selection_suites(g) + [
        g.Suite("platform-static", "a second platform-static", "script", SCRIPTS,
                [sys.executable, "-c", "pass"], None),
    ]
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    ran: list[str] = []
    monkeypatch.setattr(g, "run_suite_guarded",
                        lambda suite, log_dir, attempt: ran.append(suite.id))
    monkeypatch.setattr(sys, "argv",
                        ["run-all-gates.py", "--log-dir", str(tmp_path)])

    rc = g.main()
    out = capsys.readouterr().out

    assert rc == 2, out
    assert ran == []
    assert "platform-static" in out
    assert "every suite id must be unique" in out
    # 2 is the "nothing ran" code, so no scoreboard may claim a verdict.
    assert "GATE SCOREBOARD" not in out


def test_duplicate_id_is_rejected_even_when_only_filters_it_away(
        tmp_path, monkeypatch, capsys):
    """The check runs before selection on purpose. Filtering the duplicate out
    of this run does not make the catalog sound -- the `N of M` denominator the
    scoreboard echoes is already counting one test file twice."""
    g = _load_runner()
    stubs = _selection_suites(g) + [
        g.Suite("platform-static", "a second platform-static", "script", SCRIPTS,
                [sys.executable, "-c", "pass"], None),
    ]
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    monkeypatch.setattr(sys, "argv", [
        "run-all-gates.py",
        "--only", "server-backbone",          # matches neither duplicate
        "--log-dir", str(tmp_path),
    ])

    rc = g.main()

    assert rc == 2
    assert "platform-static" in capsys.readouterr().out


def test_windows_prefers_cmd_shims_over_extensionless_node_wrappers(monkeypatch):
    g = _load_runner()
    monkeypatch.setattr(g.os, "name", "nt")

    def fake_which(name):
        return {
            "npm": r"C:\Program Files\nodejs\npm",
            "npm.cmd": r"C:\Program Files\nodejs\npm.cmd",
            "npx": r"C:\Program Files\nodejs\npx",
            "npx.cmd": r"C:\Program Files\nodejs\npx.cmd",
        }.get(name)

    monkeypatch.setattr(g.shutil, "which", fake_which)
    assert g._npm().endswith("npm.cmd")
    assert g._npx().endswith("npx.cmd")


# --------------------------------------------------------------------------- #
# sharding
#
# CI splits the catalog across isolated runner checkouts. The danger sharding
# introduces is SILENT INCOMPLETENESS: a suite that runs in no shard leaves
# every shard green and the gate proven by nothing. These tests pin the two
# halves of the defense: the partition is deterministic and exact, and the
# fan-in verifier refuses every corruption of the shard set it can name.
# --------------------------------------------------------------------------- #
def test_measured_weights_name_only_registered_suites():
    """A renamed suite must not strand its scheduling weight: a stale key
    silently rebalances shards (the renamed suite drops to the default weight
    and can pile onto the critical shard)."""
    g = _load_runner()
    ids = {s.id for s in g.build_suites()}
    stale = sorted(set(g._MEASURED_EST_S) - ids)
    assert stale == [], f"weights for unregistered suite ids: {stale}"


@pytest.mark.parametrize("suite_id, seconds", [
    ("device-agent-tests", 65.3),
    ("platform", 175.3),
    ("server-reconcile-sessions-authority", 15.0),
])
def test_full_mode_measured_weights_replace_default(suite_id, seconds):
    g = _load_runner()
    suite = next(s for s in g.build_suites() if s.id == suite_id)
    assert g.suite_weight(suite) == seconds
    assert g.suite_weight(suite) != g._DEFAULT_EST_S


def test_partition_is_deterministic_disjoint_and_exact():
    g = _load_runner()
    suites = g.build_suites()
    catalog_ids = [s.id for s in suites]
    for n in (1, 2, 4, 8):
        first = g.partition_suites(suites, n)
        second = g.partition_suites(suites, n)
        assert [[s.id for s in b] for b in first] == \
               [[s.id for s in b] for b in second], f"n={n} not deterministic"
        union = [s.id for b in first for s in b]
        assert sorted(union) == sorted(catalog_ids), f"n={n} union != catalog"
        assert len(union) == len(set(union)), f"n={n} a suite landed twice"
    # One shard is exactly a full serial run.
    assert [s.id for s in g.partition_suites(suites, 1)[0]] == catalog_ids


def test_partition_keeps_catalog_order_within_a_shard():
    """A shard runs its suites in catalog order, exactly like a full run: the
    scoreboard stays readable against build_suites() and suite-order coupling
    bugs cannot hide behind LPT's weight ordering."""
    g = _load_runner()
    suites = g.build_suites()
    order = {s.id: i for i, s in enumerate(suites)}
    for shard in g.partition_suites(suites, 8):
        indexes = [order[s.id] for s in shard]
        assert indexes == sorted(indexes)


def test_pr_tier_three_shard_memory_rebalance(monkeypatch):
    g = _load_runner()
    suites = g.build_suites()
    tier = json.loads((Path(__file__).resolve().parent / "ci" / "pr-tier.json").read_text(encoding="utf-8"))
    monkeypatch.setenv("CODEBUILD_WEBHOOK_EVENT", "PULL_REQUEST_UPDATED")
    monkeypatch.delenv("TRUSTED_SHA", raising=False)
    monkeypatch.delenv("LEAF_PRIORITY_SUITES", raising=False)

    # Full-vitest web PR: exact membership, catalog order, balanced counts and massive browsers.
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["web/src/App.jsx"]')
    web_sel = g.select_pr_tier(suites, tier)
    web_parts = g.partition_pr_tier_suites(web_sel, 3)
    assert Counter(s.id for sh in web_parts for s in sh) == Counter(s.id for s in web_sel)
    order = {s.id: i for i, s in enumerate(web_sel)}
    for sh in web_parts:
        assert [order[s.id] for s in sh] == sorted(order[s.id] for s in sh)
    counts = [len(sh) for sh in web_parts]
    assert min(counts) >= 30 and max(counts) <= 65, f"unbalanced k=3 web PR shard counts: {counts}"
    massive = {
        s.id for s in web_sel
        if g.isolated_browser_suite(s) and g.suite_weight(s) >= g._PACKER_MASSIVE_BROWSER_MIN_S
    }
    assert len(massive) >= 4
    assert max(len(massive & {s.id for s in sh}) for sh in web_parts) <= (len(massive) + 2) // 3
    for first, second in (
        ("web-studio-panels-proof", "web-studio-panels-proof-2"),
        ("web-version-restore-proof", "web-version-restore-proof-2"),
    ):
        for sh in web_parts:
            shard_ids = {s.id for s in sh}
            assert not {first, second} <= shard_ids, (first, second, sorted(shard_ids))
    assert [len(g._WEB_VITEST_IDS & {s.id for s in sh}) for sh in web_parts] == [2, 2, 2]

    # Wave 5A: with PR scopes a server-only PR drops the web Vitest shards outright.
    monkeypatch.setenv("LEAF_CHANGED_PATHS", '["server/routers/projects.py"]')
    assert not g._WEB_VITEST_IDS & {s.id for s in g.select_pr_tier(suites, tier)}
    # Bounded-vitest server PR without PR scopes (the path a scope-less tier still
    # takes): catcher vitest uses bounded weight (not 211.2 s) and balances postgres locks.
    tier = {key: value for key, value in tier.items() if key != "pr_scopes"}
    srv_sel = g.select_pr_tier(suites, tier)
    bounded_vit = [s for s in srv_sel if s.id in g._WEB_VITEST_IDS]
    assert len(bounded_vit) == 6
    assert all(g.suite_weight(s) == g._PR_TIER_BOUNDED_VITEST_EST_S for s in bounded_vit)
    # Unbounded catalog vitest keeps its full 211.2 s weight.
    assert all(g.suite_weight(s) == 211.2 for s in suites if s.id in g._WEB_VITEST_IDS)
    srv_parts = g.partition_pr_tier_suites(srv_sel, 3)
    assert Counter(s.id for sh in srv_parts for s in sh) == Counter(s.id for s in srv_sel)
    pg_loads = [sum(g.suite_weight(s) for s in sh if "postgres" in g._packer_locks(s)) for sh in srv_parts]
    assert max(pg_loads) < 300.0 and min(pg_loads) >= 100.0, f"postgres piled onto one shard: {pg_loads}"
    for count in (1, 2, 4, 8):
        assert g.partition_pr_tier_suites(srv_sel, count) == g.partition_suites(srv_sel, count)


def test_partition_separates_all_six_web_vitest_suites():
    g = _load_runner()
    suites = g.build_suites()
    web_ids = {f"web-vitest-{shard}" for shard in range(1, 7)}
    assert {s.id for s in suites if s.id.startswith("web-vitest")} == web_ids
    assert all(g._MEASURED_EST_S[sid] == 211.2 for sid in web_ids)
    partitions_3 = g.partition_suites(suites, 3)
    counts_3 = [len(web_ids & {s.id for s in shard}) for shard in partitions_3]
    assert counts_3 == [2, 2, 2]
    partitions_6 = g.partition_suites(suites, 6)
    counts_6 = [len(web_ids & {s.id for s in shard}) for shard in partitions_6]
    assert counts_6 == [1, 1, 1, 1, 1, 1]


def test_partition_separates_massive_browsers_barriers_and_is_host_independent(monkeypatch):
    g = _load_runner()
    suites = g.build_suites()
    massive = {
        "web-studio-panels-proof",
        "web-studio-panels-proof-2",
        "web-version-restore-proof",
        "web-version-restore-proof-2",
        "web-ios-ship-surface-proof",
        "web-async-author-stage",
    }
    barriers = g._PRELUDE_WRITERS | g._SERVICE_SMOKE_SUITES
    for shard_count in (6, 7):
        parts = g.partition_suites(suites, shard_count)
        massive_counts = [len(massive & {s.id for s in sh}) for sh in parts]
        assert sum(massive_counts) == 6 and max(massive_counts) == 1, (shard_count, massive_counts)
        barrier_counts = [len(barriers & {s.id for s in sh}) for sh in parts]
        assert sum(barrier_counts) == len(barriers) and max(barrier_counts) == 1, (shard_count, barrier_counts)
    # Partition must be identical regardless of host RAM (fan-in determinism).
    monkeypatch.setattr(g, "_effective_mem_bytes", lambda: 4 * 2 ** 30)
    low_ram = [[s.id for s in sh] for sh in g.partition_suites(suites, 6)]
    monkeypatch.setattr(g, "_effective_mem_bytes", lambda: 64 * 2 ** 30)
    high_ram = [[s.id for s in sh] for sh in g.partition_suites(suites, 6)]
    monkeypatch.setattr(g, "_effective_mem_bytes", lambda: None)
    unknown_ram = [[s.id for s in sh] for sh in g.partition_suites(suites, 6)]
    assert low_ram == high_ram == unknown_ram
    # Synthetic suites with empty argv must pack cleanly.
    stubs = [g.Suite(f"stub-{i}", f"stub {i}", "pytest", g.REPO, [], 1) for i in range(4)]
    stub_parts = g.partition_suites(stubs, 2)
    assert sorted(s.id for sh in stub_parts for s in sh) == [s.id for s in stubs]


@pytest.mark.parametrize("cpus, mem_bytes, override, expected", [
    (2, 4 * 2 ** 30, None, 2),
    (4, 8 * 2 ** 30, None, 2),
    (6, 8 * 2 ** 30, None, 3),
    (8, 8 * 2 ** 30, None, 3),
    (8, 10 * 2 ** 30, None, 4),
    (8, 15 * 2 ** 30, None, 4),
    (36, 72 * 2 ** 30, None, 4),
    (8, 6 * 2 ** 30, None, 2),
    (8, 15 * 2 ** 30, "2", 2),
    (8, 15 * 2 ** 30, "1", 1),
    (8, 15 * 2 ** 30, "5", 4),
    (8, 15 * 2 ** 30, "bad", 4),
])
def test_resolve_vitest_max_workers_respects_quota_memory_and_override(cpus, mem_bytes, override, expected):
    g = _load_runner()
    assert g.resolve_vitest_max_workers(cpus, mem_bytes, override=override) == expected
    rewritten = g._apply_vitest_max_workers(
        ["npm", "run", "test:unit", "--", "--shard=1/6", "--maxWorkers=2"], expected)
    assert rewritten[-1] == f"--maxWorkers={expected}"


def test_x04_intake_selection_four_way_split_preserves_files_and_floor():
    g = _load_runner()
    by_id = {s.id: s for s in g.build_suites()}
    ids = [
        "server-x04-intake-selection",
        "server-x04-intake-selection-2",
        "server-x04-intake-selection-3",
        "server-x04-intake-selection-4",
    ]
    all_files = []
    for sid in ids:
        suite = by_id[sid]
        files = [a for a in suite.argv if str(a).startswith("tests/")]
        assert 55 <= len(files) <= 65, (sid, len(files))
        assert suite.kind == "pytest" and suite.cwd == g.SERVER
        assert g.conflict_resources(suite) == frozenset()
        all_files.extend(files)
    assert len(all_files) == 242 and len(set(all_files)) == 242
    assert sum(by_id[sid].expected for sid in ids) >= 1934


def test_partition_separates_the_two_heaviest_suites():
    """LPT sanity: the top two weights must never share a shard at n=8 —
    if they do, the weights or the assignment loop regressed and the critical
    shard quietly doubles."""
    g = _load_runner()
    heavy = sorted(g._MEASURED_EST_S, key=g._MEASURED_EST_S.get, reverse=True)[:2]
    for shard in g.partition_suites(g.build_suites(), 8):
        ids = {s.id for s in shard}
        assert not (heavy[0] in ids and heavy[1] in ids)


def test_catalog_fingerprint_is_stable_and_sensitive():
    """The fan-in trusts shards only when they hashed the same catalog. Same
    catalog -> same value; touching a floor or a command -> different value."""
    g = _load_runner()
    suites = g.build_suites()
    base = g.catalog_fingerprint(suites)
    assert base == g.catalog_fingerprint(g.build_suites())

    import dataclasses
    floor_moved = list(suites)
    floor_moved[0] = dataclasses.replace(suites[0], expected=(suites[0].expected or 0) + 1)
    assert g.catalog_fingerprint(floor_moved) != base

    argv_moved = list(suites)
    argv_moved[0] = dataclasses.replace(suites[0], argv=list(suites[0].argv) + ["-k", "x"])
    assert g.catalog_fingerprint(argv_moved) != base

    cwd_moved = list(suites)
    cwd_moved[0] = dataclasses.replace(suites[0], cwd=suites[0].cwd / "elsewhere")
    assert g.catalog_fingerprint(cwd_moved) != base


def test_every_platform_static_file_is_registered_in_platform_static():
    """The hole this closes shipped twice for real: db_primitives/db_readiness
    (pre-#29) and then test_overlay_store_static.py (T1 lane) each sat outside
    the gate because the platform-static target list is hand-written. Pin the
    list against the glob so the NEXT *_static.py cannot run nowhere."""
    g = _load_runner()
    suites = {s.id: s for s in g.build_suites()}
    static = suites["platform-static"]
    registered = {Path(str(arg)).name for arg in static.argv if str(arg).endswith(".py")}
    on_disk = {p.name for p in (REPO / "platform" / "tests").glob("*_static.py")}
    dedicated = {name for name, owner in g.PLATFORM_SINGLE_OWNER_FILES.items()
                 if name.endswith("_static.py") and owner != static.id}
    for name in dedicated:
        owner = suites[g.PLATFORM_SINGLE_OWNER_FILES[name]]
        assert (REPO / "platform/tests" / name).relative_to(owner.cwd).as_posix() in owner.argv
    assert not registered & dedicated
    missing = sorted(on_disk - registered - dedicated)
    assert missing == [], (
        f"platform/tests/*_static.py not registered in platform-static: {missing}")


_PLATFORM_COLLECTION_MARKER = "CI10X_PLATFORM_COLLECTION="
_PLATFORM_COLLECTION_DSN = "postgresql://ci10x:unused@127.0.0.1:1/collect_only"


def _single_owner_named_plugins(names):
    # Anonymous registrations use process-specific object ids as their names.
    return sorted(name for name in names if not name.isdigit())


def pytest_collection_finish(session):
    """Collection-only observer, loaded explicitly with -p test_gate_runner.

    Terminal verbosity (-q is already in suite.argv) can hide node IDs entirely.
    Report actual items and pytest's resolved root/conftests rather than parsing
    filenames or assuming how pytest chose its collection topology.
    """
    nodes = []
    conftests = {}
    for item in session.items:
        # Resolve the file independently of rootdir before retaining its repo
        # relative spelling; only the function/parameter suffix uses nodeid.
        file = item.path.resolve().relative_to(REPO).as_posix()
        suffix = item.nodeid.partition("::")[2]
        nodes.append(file + "::" + suffix)
        if file not in conftests:
            conftests[file] = sorted(
                str(Path(module.__file__).resolve()) for module in
                session.config.pluginmanager._getconftestmodules(item.path))
    config = session.config
    manager = config.pluginmanager
    payload = {"nodes": nodes, "conftests": conftests,
               "rootdir": str(config.rootpath.resolve()),
               "inifile": str(config.inipath.resolve()) if config.inipath else None,
               "addopts": list(config.getini("addopts")),
               "env_addopts": os.environ.get("PYTEST_ADDOPTS", ""),
               "plugins": _single_owner_named_plugins(
                   name for name, plugin in manager.list_name_plugin()
                   if plugin is not None and plugin not in manager._conftest_plugins)}
    session.config.pluginmanager.get_plugin("terminalreporter").write_line(
        _PLATFORM_COLLECTION_MARKER + json.dumps(payload))


def _platform_collection_env(g, suite):
    # Same clean_env + gate-DSN/alias merge as run_suite, with a nonconnecting
    # DSN instead of a live probe. DATABASE_URL is also required for the static
    # owner: conftest otherwise ignores DB files and hides most of the catalog.
    env = g.clean_env()
    env["DATABASE_URL"] = _PLATFORM_COLLECTION_DSN
    if suite.db_gated or suite.uses_database:
        env.update(dict.fromkeys(suite.db_env_aliases, _PLATFORM_COLLECTION_DSN))
    # Load only the observer above; suite targets, cwd, plugins and selection
    # options are retained. This directory contains no platform shadow package.
    env["PYTHONPATH"] = str(SCRIPTS) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _collect_platform_suite(g, suite):
    argv = [*suite.argv, "--collect-only", "-q", "-p", "test_gate_runner"]
    proc = subprocess.run(
        argv, cwd=suite.cwd, env=_platform_collection_env(g, suite),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=min(suite.timeout_s, 180))
    output = proc.stdout + "\n" + proc.stderr
    assert proc.returncode == 0, f"{suite.id} collection failed:\n{output}"
    reports = [line.removeprefix(_PLATFORM_COLLECTION_MARKER)
               for line in proc.stdout.splitlines()
               if line.startswith(_PLATFORM_COLLECTION_MARKER)]
    assert len(reports) == 1, f"{suite.id}: missing collection evidence\n{output}"
    report = json.loads(reports[0])
    assert report["nodes"], f"{suite.id}: empty collection"
    assert len(report["nodes"]) == len(set(report["nodes"])), (
        f"{suite.id}: repeated nodes within suite")
    return report


@pytest.fixture(scope="module")
def platform_family_collection(tmp_path_factory):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    g = _load_runner()
    family = [s for s in g.build_suites()
              if s.cwd == REPO / "platform" or s.id.startswith("platform")]
    # The simulator is a script, not a pytest suite; it has no pytest nodes.
    assert {s.id for s in family if s.kind != "pytest"} == {"platform-simgate-self-test"}
    suites = {s.id: s for s in family if s.kind == "pytest"}
    broad = suites["platform"]
    original = replace(broad, argv=g._py_pytest(f"{REPO.name}/platform/tests"))

    def compute():
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = {sid: pool.submit(_collect_platform_suite, g, suite)
                    for sid, suite in suites.items()}
            base_fut = pool.submit(_collect_platform_suite, g, original)
            inventories = {sid: fut.result() for sid, fut in futs.items()}
            baseline = base_fut.result()
        return {"inventories": inventories, "baseline": baseline}

    # Share across pytest-xdist workers so the three single-owner tests don't
    # each spawn 28 pytest --collect-only subprocesses on separate workers.
    if os.environ.get("PYTEST_XDIST_WORKER"):
        shared_dir = tmp_path_factory.getbasetemp().parent
        cache_file = shared_dir / "platform_family_collection.json"
        lock_dir = shared_dir / "platform_family_collection.lock"
        payload = None
        acquired = False
        deadline = time.monotonic() + 240.0
        while time.monotonic() < deadline:
            if cache_file.is_file():
                payload = json.loads(cache_file.read_text(encoding="utf-8"))
                break
            try:
                lock_dir.mkdir()
                acquired = True
                break
            except FileExistsError:
                time.sleep(0.05)
        if payload is None:
            try:
                if cache_file.is_file():
                    payload = json.loads(cache_file.read_text(encoding="utf-8"))
                else:
                    payload = compute()
                    tmp_file = shared_dir / f"platform_family_collection.{os.getpid()}.tmp"
                    tmp_file.write_text(json.dumps(payload), encoding="utf-8")
                    tmp_file.replace(cache_file)
            finally:
                if acquired:
                    try:
                        lock_dir.rmdir()
                    except OSError:
                        pass
        inventories, baseline = payload["inventories"], payload["baseline"]
    else:
        payload = compute()
        inventories, baseline = payload["inventories"], payload["baseline"]

    # These two proofs disappear in an unconfigured directory collection.
    for name in ("test_overlay_store_postgres.py", "test_annotation_store_postgres.py"):
        assert f"platform/tests/{name}" in baseline["conftests"]
    return g, suites, inventories, baseline


def _assert_platform_single_owner(g, inventories):
    owners = {}
    for sid, report in inventories.items():
        for node in report["nodes"]:
            owners.setdefault(node, []).append(sid)
    duplicates = {node: ids for node, ids in owners.items()
                  if len(ids) > 1 and node.partition("::")[0] not in
                  g.JUSTIFIED_DUPLICATE_NODES}
    assert not duplicates, "platform nodes have multiple owners:\n" + "\n".join(
        f"{node}: {', '.join(ids)}" for node, ids in sorted(duplicates.items()))
    assert all(reason.strip() for reason in g.JUSTIFIED_DUPLICATE_NODES.values())


def test_platform_files_have_single_owner(platform_family_collection):
    _g, _suites, inventories, _baseline = platform_family_collection
    # Use actual collected items, not argv filenames: a registered file may
    # still collect nothing because of conftest or a narrowing selection flag.
    owners = {}
    for sid, report in inventories.items():
        for file in {node.partition("::")[0] for node in report["nodes"]}:
            owners.setdefault(file, []).append(sid)
    files = {path.relative_to(REPO).as_posix()
             for path in (REPO / "platform" / "tests").glob("test_*.py")}
    invalid = {file: owners.get(file, []) for file in files
               if len(owners.get(file, [])) != 1}
    assert not invalid, "platform files must have exactly one collected owner:\n" + "\n".join(
        f"{file}: {', '.join(ids) or 'unowned'}" for file, ids in sorted(invalid.items()))


def _single_owner_node_counts(nodes):
    """UUID-normalized equivalence DIAGNOSTIC, not stable-id certification."""
    # Collection-time UUID ids are unstable; preserve every other node segment
    # and multiplicity so normalization cannot hide missing or extra cases.
    uuid_param = re.compile(
        r"\[[^\[\]]*[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
        r"[0-9a-f]{4}-[0-9a-f]{12}[^\[\]]*\]")
    return Counter(uuid_param.sub("[<uuid-param>]", node) for node in nodes)


def test_single_owner_normalizes_random_param_ids():
    node = "platform/tests/test_example.py::test_receipt"
    before = [
        node + "[project_id-ba9bd722-1234-4567-89ab-0123456789ab]",
        node + "[project_id-ba9bd722-1234-4567-89ab-0123456789ac]",
        node + "[stable-id]",
    ]
    after = [
        node + "[project_id-8133d4f0-abcd-4567-89ab-abcdef012345]",
        node + "[project_id-8133d4f0-abcd-4567-89ab-abcdef012346]",
        node + "[stable-id]",
    ]
    expected = _single_owner_node_counts(before)
    assert expected == _single_owner_node_counts(reversed(after))
    assert expected != _single_owner_node_counts(after[1:])
    assert expected != _single_owner_node_counts([*after, after[0]])
    assert expected != _single_owner_node_counts(after[:-1])
    assert expected != _single_owner_node_counts([*after, node + "[extra-id]"])
    assert expected != _single_owner_node_counts([*after[:-1], node + "[changed-id]"])


def test_single_owner_normalizes_anonymous_plugin_names():
    before = ["139850275137792", "anyio", "test_gate_runner"]
    after = ["test_gate_runner", "140401082378496", "anyio"]
    expected = _single_owner_named_plugins(before)
    assert expected == ["anyio", "test_gate_runner"]
    assert expected == _single_owner_named_plugins(after)
    assert expected != _single_owner_named_plugins([*after, "different_plugin"])
    assert expected != _single_owner_named_plugins(["140401082378496", "anyio"])


def test_platform_family_nodes_have_single_owner(platform_family_collection):
    """Check ownership and a UUID-normalized collection equivalence DIAGNOSTIC."""
    g, suites, inventories, baseline = platform_family_collection
    _assert_platform_single_owner(g, inventories)
    before = _single_owner_node_counts(baseline["nodes"])
    after = _single_owner_node_counts(
        node for report in inventories.values() for node in report["nodes"]
        if node.startswith("platform/tests/"))
    assert before == after, (
        f"platform collection equivalence DIAGNOSTIC changed: missing={sorted(before - after)}, "
        f"added={sorted(after - before)}")
    # Recheck the recorded alias grep over all platform modules, covering every
    # excluded file's platform import closure, including conftest's imports.
    alias_readers = {p.name for p in (REPO / "platform").rglob("*.py")
                     if any(alias in p.read_text(encoding="utf-8")
                            for alias in suites["platform"].db_env_aliases)}
    # bsp43_pg_probe.py lists the aliases and is imported only by
    # test_bsp43_checkout_custody_postgres.py, which stays in platform.
    assert alias_readers == {"test_overlay_store_postgres.py", "test_annotation_store_postgres.py",
                             "bsp43_pg_probe.py"}
    for filename, owner_id in g.PLATFORM_SINGLE_OWNER_FILES.items():
        file = "platform/tests/" + filename
        owner = suites[owner_id]
        assert not owner.opt_in_env
        assert not any(arg in ("-k", "-m", "--deselect") or
                       arg.startswith(("--deselect=", "-k", "-m"))
                       for arg in owner.argv[3:])
        if not filename.endswith("_static.py") or filename == "test_db_primitives_static.py":
            assert owner.db_gated or owner.uses_database, f"{file}: owner loses database"
        original_nodes = _single_owner_node_counts(
            node for node in baseline["nodes"] if node.partition("::")[0] == file)
        owned_nodes = _single_owner_node_counts(
            node for node in inventories[owner_id]["nodes"]
            if node.partition("::")[0] == file)
        assert original_nodes and original_nodes == owned_nodes, (
            f"{file}: collection equivalence DIAGNOSTIC: owner drops nodes")
        # Different rootdirs are equivalent only with the same configuration
        # and plugins. Nodes above already use resolved file identities.
        for setting in ("inifile", "addopts", "env_addopts", "plugins"):
            assert inventories[owner_id][setting] == baseline[setting], (
                f"{file}: {setting} differs: owner={inventories[owner_id][setting]!r}, "
                f"baseline={baseline[setting]!r}")
        assert inventories[owner_id]["conftests"][file] == baseline["conftests"][file], file


def test_platform_single_owner_guard_rejects_restored_file(
        platform_family_collection, monkeypatch):
    g, suites, inventories, _baseline = platform_family_collection
    filename = "test_ios_ship_source_catalog_static.py"
    broad = suites["platform"]
    target = f"{REPO.name}/platform/tests/{filename}"
    assert target not in broad.argv
    monkeypatch.setattr(broad, "argv", [*broad.argv, target])
    changed = {**inventories, "platform": _collect_platform_suite(g, broad)}
    with pytest.raises(AssertionError, match=filename + r".*platform, platform-ios-ship-source-catalog-static"):
        _assert_platform_single_owner(g, changed)


def _shard_stub_suites(g):
    suites = [
        g.Suite(sid, sid, "pytest", SCRIPTS, [sys.executable, "-c", "pass"], 1)
        for sid in ("stub-alpha", "stub-beta", "stub-gamma", "stub-delta")
    ]
    # One gated suite so a LEGITIMATE suite-level SKIP is representable:
    # the verifier allows SKIP only for suites with a suite-level skip gate.
    suites.append(g.Suite("stub-gated", "stub-gated", "pytest", SCRIPTS,
                          [sys.executable, "-c", "pass"], 1, db_gated=True))
    return suites


def test_sharded_main_runs_exactly_its_partition_and_writes_result_json(
        tmp_path, monkeypatch, capsys):
    g = _load_runner()
    stubs = _shard_stub_suites(g)
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    ran: list[str] = []

    def fake_run(suite, log_dir, attempt):
        ran.append(suite.id)
        return g.Result(suite, "PASS", "1", 0.1,
                        counts={"got": 1, "passed": 1, "skipped": 0})

    monkeypatch.setattr(g, "run_suite_guarded", fake_run)
    result_path = tmp_path / "shard0.json"
    monkeypatch.setattr(sys, "argv", [
        "run-all-gates.py", "--shard-count", "2", "--shard-index", "0",
        "--result-json", str(result_path), "--log-dir", str(tmp_path),
    ])

    rc = g.main()
    out = capsys.readouterr().out

    assert rc == 0
    want = [s.id for s in g.partition_suites(stubs, 2)[0]]
    assert ran == want
    assert "--shard-count 2 --shard-index 0" in out
    data = __import__("json").loads(result_path.read_text(encoding="utf-8"))
    assert data["schema"] == 1
    assert data["catalog_fingerprint"] == g.catalog_fingerprint(stubs)
    assert data["shard_count"] == 2 and data["shard_index"] == 0
    assert data["suite_ids"] == want
    assert data["any_fail"] is False
    assert data["executed_total"] == sum(
        e["executed"] for e in data["results"])


def test_shard_cli_rejects_incoherent_flag_combinations(tmp_path):
    """Each of these would otherwise run a set nobody asked for — the exact
    silence class the --only hardening closed. All must exit 2 running
    nothing."""
    cases = (
        ["--shard-count", "8"],                                   # no index
        ["--shard-count", "8", "--shard-index", "8"],             # out of range
        ["--shard-count", "8", "--shard-index", "-1"],            # out of range
        ["--shard-count", "0", "--shard-index", "0"],             # bad count
        ["--shard-count", "2", "--shard-index", "1",
         "--only", "platform-static"],                            # missing plan, nonzero
        ["--verify-shard-results", str(tmp_path),
         "--shard-count", "2"],                                   # mixed modes
        ["--prior-proofs-dir", str(tmp_path)],                    # no fan-in
    )
    for extra in cases:
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "run-all-gates.py"),
             "--log-dir", str(tmp_path)] + extra,
            cwd=str(REPO), capture_output=True, text=True, timeout=300,
            encoding="utf-8", errors="replace",
        )
        assert proc.returncode == 2, (extra, proc.stdout + proc.stderr)
        assert "GATE SCOREBOARD" not in proc.stdout, extra


def _write_shard_files(g, suites, tmp_path, *, statuses=None):
    """Round-trip helper: produce shard result files through the REAL writer,
    so the verifier tests exercise the same JSON shape CI produces."""
    import json as _json
    statuses = statuses or {}
    fingerprint = g.catalog_fingerprint(suites)
    parts = g.partition_suites(suites, 2)
    for i, part in enumerate(parts):
        results = []
        attempts = {}
        for s in part:
            status = statuses.get(s.id, "PASS")
            results.append(g.Result(
                s, status, "1" if status != "SKIP" else "skip", 0.1,
                counts=({"got": 1, "passed": 1, "skipped": 0}
                        if status != "SKIP" else {})))
            attempts[s.id] = 1
        g.write_result_json(
            str(tmp_path / f"gate-shard-{i}" / "gate-result.json"),
            fingerprint=fingerprint, total=len(suites), shard_count=2,
            shard_index=i, selection=f"--shard-count 2 --shard-index {i}",
            suites=part, results=results, attempts_by_id=attempts, wall=0.2)
    return _json


def test_verifier_accepts_a_complete_passing_shard_set(tmp_path, monkeypatch, capsys):
    g = _load_runner()
    stubs = _shard_stub_suites(g)
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    _write_shard_files(g, stubs, tmp_path)

    assert g.verify_shard_results(tmp_path) == 0
    assert "PROVEN" in capsys.readouterr().out


def test_verifier_refuses_every_corruption_of_the_shard_set(tmp_path, monkeypatch, capsys):
    g = _load_runner()
    stubs = _shard_stub_suites(g)
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    _json = _write_shard_files(g, stubs, tmp_path)

    def reload(mutate):
        """Fresh good set, one named corruption, verifier must return 1."""
        for child in tmp_path.iterdir():
            if child.is_dir():
                for f in child.iterdir():
                    f.unlink()
                child.rmdir()
            else:
                child.unlink()
        _write_shard_files(g, stubs, tmp_path)
        mutate()
        rc = g.verify_shard_results(tmp_path)
        out = capsys.readouterr().out
        assert rc == 1, out
        return out

    shard0 = tmp_path / "gate-shard-0" / "gate-result.json"
    shard1 = tmp_path / "gate-shard-1" / "gate-result.json"

    def load(p):
        return _json.loads(p.read_text(encoding="utf-8"))

    def dump(p, d):
        p.write_text(_json.dumps(d), encoding="utf-8")

    # A shard never ran.
    out = reload(lambda: shard1.unlink())
    assert "missing shard result" in out

    # The same shard reported twice (and its twin missing).
    def duplicate_index():
        d = load(shard1)
        d["shard_index"] = 0
        dump(shard1, d)
    out = reload(duplicate_index)
    assert "more than once" in out

    # A shard ran a different catalog (fingerprint mismatch).
    def poison_fingerprint():
        d = load(shard0)
        d["catalog_fingerprint"] = "0" * 64
        dump(shard0, d)
    out = reload(poison_fingerprint)
    assert "fingerprint mismatch" in out

    # A shard ran a hand-typed subset instead of its assigned slice.
    def hand_typed_subset():
        d = load(shard0)
        d["suite_ids"] = d["suite_ids"][:-1]
        d["results"] = d["results"][:-1]
        d["executed_total"] = sum(e["executed"] or 0 for e in d["results"])
        dump(shard0, d)
    out = reload(hand_typed_subset)
    assert "differs from the deterministic partition" in out

    # A shard stopped early: results do not cover its suite set.
    def early_stop():
        d = load(shard0)
        d["results"] = d["results"][:-1]
        d["executed_total"] = sum(e["executed"] or 0 for e in d["results"])
        dump(shard0, d)
    out = reload(early_stop)
    assert "do not cover its suite set" in out

    # The file's own arithmetic is broken.
    def broken_total():
        d = load(shard0)
        d["executed_total"] = 999
        dump(shard0, d)
    out = reload(broken_total)
    assert "!= per-suite sum" in out

    # A suite failed.
    def one_fail():
        d = load(shard0)
        d["results"][0]["status"] = "FAIL"
        dump(shard0, d)
    out = reload(one_fail)
    assert "FAILED suites" in out

    # Shards disagree on the shard count.
    def count_disagreement():
        d = load(shard1)
        d["shard_count"] = 3
        dump(shard1, d)
    out = reload(count_disagreement)
    assert "disagree on shard_count" in out


def test_verifier_reports_an_empty_results_dir_as_failure(tmp_path, capsys):
    g = _load_runner()
    assert g.verify_shard_results(tmp_path) == 1
    assert "no shard result files" in capsys.readouterr().out


def test_verifier_accepts_a_gated_suite_level_skip(tmp_path, monkeypatch, capsys):
    g = _load_runner()
    stubs = _shard_stub_suites(g)
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    _write_shard_files(g, stubs, tmp_path, statuses={"stub-gated": "SKIP"})

    assert g.verify_shard_results(tmp_path) == 0
    assert "PROVEN" in capsys.readouterr().out


def test_verifier_refuses_pass_below_the_suite_floor(tmp_path, monkeypatch, capsys):
    """sol-critic #436 round 2: a fabricated PASS with executed 0 (and a
    consistent executed_total) cleared every check — a suite could run
    nowhere while the gate reported green. The verifier holds the real
    catalog, so it re-checks executed against each suite's own floor."""
    g = _load_runner()
    stubs = _shard_stub_suites(g)
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    _json = _write_shard_files(g, stubs, tmp_path)

    shard0 = tmp_path / "gate-shard-0" / "gate-result.json"
    d = _json.loads(shard0.read_text(encoding="utf-8"))
    d["results"][0]["executed"] = 0
    d["executed_total"] = sum(e["executed"] or 0 for e in d["results"])
    shard0.write_text(_json.dumps(d), encoding="utf-8")

    rc = g.verify_shard_results(tmp_path)
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "below its floor" in out


def test_verifier_refuses_an_ungated_suite_level_skip(tmp_path, monkeypatch, capsys):
    """Suite-level SKIP is a runner behavior reserved for db_gated/opt-in
    suites; a result file claiming SKIP for any other suite is a suite that
    silently ran nowhere (sol-critic #436 round 2)."""
    g = _load_runner()
    stubs = _shard_stub_suites(g)
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    _write_shard_files(g, stubs, tmp_path, statuses={"stub-alpha": "SKIP"})

    rc = g.verify_shard_results(tmp_path)
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "no suite-level skip gate" in out


def test_verifier_refuses_non_integer_or_negative_executed_counts(
        tmp_path, monkeypatch, capsys):
    """sol-critic #436 round 4: bool subclasses int, so a corrupt
    `executed: true` satisfied isinstance(executed, int) and cleared a floor
    of 1; negative counts were equally acceptable to the floorless branch.
    Both must be refused as proof of nothing."""
    g = _load_runner()
    stubs = _shard_stub_suites(g)
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    _json = _write_shard_files(g, stubs, tmp_path)

    for poison in (True, -1):
        shard0 = tmp_path / "gate-shard-0" / "gate-result.json"
        d = _json.loads(shard0.read_text(encoding="utf-8"))
        d["results"][0]["executed"] = poison
        d["executed_total"] = sum(
            e["executed"] or 0 for e in d["results"])
        shard0.write_text(_json.dumps(d), encoding="utf-8")

        rc = g.verify_shard_results(tmp_path)
        out = capsys.readouterr().out
        assert rc == 1, (poison, out)
        assert "below its floor" in out, (poison, out)


def test_verifier_names_corrupt_result_entries_instead_of_crashing(
        tmp_path, monkeypatch, capsys):
    g = _load_runner()
    stubs = _shard_stub_suites(g)
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    _json = _write_shard_files(g, stubs, tmp_path)

    shard0 = tmp_path / "gate-shard-0" / "gate-result.json"
    d = _json.loads(shard0.read_text(encoding="utf-8"))
    d["results"] = [42] + d["results"][1:]
    shard0.write_text(_json.dumps(d), encoding="utf-8")

    rc = g.verify_shard_results(tmp_path)   # must NOT raise
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "non-object" in out


def test_fingerprint_ignores_toolchain_paths_but_not_targets():
    """The fan-in of run 30938231420 refused all eight shards because it
    resolved a different npm path than the shard jobs (no setup-node in the
    fan-in). Toolchain identity is part of the catalog; toolchain LOCATION is
    part of the job image."""
    g = _load_runner()

    def stub(argv):
        return [g.Suite("s", "s", "vitest", SCRIPTS, argv, 1)]

    linux_npm = g.catalog_fingerprint(stub(["/usr/local/bin/npm", "test"]))
    tool_npm = g.catalog_fingerprint(stub(["/opt/hostedtoolcache/node/20/bin/npm", "test"]))
    win_npm = g.catalog_fingerprint(stub([r"C:\Program Files\nodejs\npm.cmd", "test"]))
    assert linux_npm == tool_npm == win_npm

    other_target = g.catalog_fingerprint(stub(["/usr/local/bin/npm", "run", "e2e"]))
    assert other_target != linux_npm
    npx_instead = g.catalog_fingerprint(stub(["/usr/local/bin/npx", "test"]))
    assert npx_instead != linux_npm


def test_catalog_fingerprint_does_not_depend_on_the_checkout_directory_name(tmp_path, monkeypatch):
    g = _load_runner()
    for name in ("source", "relay-src.Ab12Cd"):
        tests = tmp_path / name / "platform" / "tests"
        tests.mkdir(parents=True)
        (tests / "test_example.py").write_text("def test_example(): pass\n", encoding="utf-8")
    source = g.selection_catalog(tmp_path / "source")
    relay = g.selection_catalog(tmp_path / "relay-src.Ab12Cd")
    assert source["catalog_sha256"] == relay["catalog_sha256"]

    build_suites = g.build_suites

    def changed_target():
        suites = build_suites()
        suite = next(s for s in suites if s.id == "platform")
        target = suite.argv.index(f"{g.REPO.name}/platform/tests/test_example.py")
        suite.argv[target] = f"{g.REPO.name}/platform/tests/test_changed.py"
        return suites

    monkeypatch.setattr(g, "build_suites", changed_target)
    changed = g.selection_catalog(tmp_path / "relay-src.Ab12Cd")
    assert changed["catalog_sha256"] != source["catalog_sha256"]


@pytest.mark.parametrize("arg, expected", [
    ("relay-src.Ab12Cd/platform/tests", "<REPO>/platform/tests"),
    ("/x/relay-src.Ab12Cd/server/a.py", "<REPO>/server/a.py"),
    ("relay-src.Ab12Cd", "<REPO>"),
    ("/x/relay-src.Ab12Cd", "<REPO>"),
    ("--rootdir=relay-src.Ab12Cd/platform", "--rootdir=<REPO>/platform"),
    (r"relay-src.Ab12Cd\platform\tests", "<REPO>/platform/tests"),
    (r"\x\relay-src.Ab12Cd\server\a.py", "<REPO>/server/a.py"),
    ("-q", "-q"),
    ("tests/x.py", "tests/x.py"),
    ("/usr/bin/env", "/usr/bin/env"),
    ("--maxWorkers=2", "--maxWorkers=2"),
    ("relay-src.Ab12Cdx/y", "relay-src.Ab12Cdx/y"),
    (r"tests\x.py", r"tests\x.py"),
    (r"--rootdir=tests\x.py", r"--rootdir=tests\x.py"),
])
def test_fingerprint_arg_canonicalizes_only_checkout_targets(monkeypatch, arg, expected):
    g = _load_runner()
    monkeypatch.setattr(g, "REPO", Path("/x/relay-src.Ab12Cd"))
    assert g._fingerprint_arg(arg, parent_relative=True) == expected
    assert g._fingerprint_arg(
        "relay-src.Ab12Cd/platform/tests", parent_relative=False) == "relay-src.Ab12Cd/platform/tests"
    assert g._fingerprint_arg(
        "/x/relay-src.Ab12Cd/server/a.py", parent_relative=False) == "<REPO>/server/a.py"
    monkeypatch.setattr(g, "REPO", Path("/x/src"))
    assert g._fingerprint_arg(
        "src/components/x.test.js", parent_relative=False) == "src/components/x.test.js"


def test_fingerprint_ignores_the_checkout_root_but_not_the_suite_directory(monkeypatch):
    """Run 32018150977 flipped the eight shards onto CodeBuild-hosted runners,
    which hand every job its OWN checkout root
    (/codebuild/output/src<random>/src/actions-runner/_work/...). Hashing cwd
    raw meant no two shards agreed with each other or with the ubuntu-latest
    fan-in, so all eight were refused as "catalog fingerprint mismatch" while
    every suite inside them had passed. Same class as the argv[0] problem
    above: the suite's position RELATIVE to the repo is the catalog fact, the
    root in front of it belongs to the job."""
    g = _load_runner()

    def fp(root: str, *cwds: str) -> str:
        monkeypatch.setattr(g, "REPO", Path(root))
        return g.catalog_fingerprint([
            g.Suite(f"s{i}", "s", "pytest", Path(c), ["<PYTHON>", "-m", "pytest"], 1)
            for i, c in enumerate(cwds)])

    hosted = "/home/runner/work/leaf-web-demo/leaf-web-demo"
    build_a = "/codebuild/output/src894000388/src/actions-runner/_work/leaf-web-demo/leaf-web-demo"
    build_b = "/codebuild/output/src111222333/src/actions-runner/_work/leaf-web-demo/leaf-web-demo"

    # Each layout carries an IN-repo cwd (server/) and the repo-PARENT cwd the
    # platform suites run from, so the outside-the-repo case is covered too.
    def layout(root: str) -> str:
        return fp(root, f"{root}/server", str(Path(root).parent))

    assert layout(hosted) == layout(build_a) == layout(build_b)

    # ...and the value stays fully sensitive to the catalog itself: a suite
    # that moves directory, inside the repo or out of it, still rehashes.
    assert fp(hosted, f"{hosted}/da", str(Path(hosted).parent)) != layout(hosted)
    assert fp(hosted, f"{hosted}/server", hosted) != layout(hosted)


def test_verifier_refuses_a_status_it_does_not_recognize(tmp_path, monkeypatch, capsys):
    """sol-critic #436 round 1: the verifier rejected only the literal FAIL
    status, so a corrupt result file carrying an unknown status (say NOT_RUN)
    for every suite still counted as complete coverage and printed PROVEN —
    fail-open in the acceptance instrument itself. Every status must be a
    recognized terminal value."""
    g = _load_runner()
    stubs = _shard_stub_suites(g)
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    _json = _write_shard_files(g, stubs, tmp_path)

    shard0 = tmp_path / "gate-shard-0" / "gate-result.json"
    d = _json.loads(shard0.read_text(encoding="utf-8"))
    d["results"][0]["status"] = "NOT_RUN"
    shard0.write_text(_json.dumps(d), encoding="utf-8")

    rc = g.verify_shard_results(tmp_path)
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "unrecognized status" in out


# --------------------------------------------------------------------------- #
# tree-bound gate proof (operator decision D3, 2026-08-05)
#
# The proof lets an identical tree skip the 8-shard re-run on the push-to-main
# build. The danger it introduces is a VACUOUS SKIP: a proof that binds the
# wrong tree, a fabricated document, or an emission from a checkout whose
# working tree is not the tree the suites ran on. These tests pin both halves:
# emission refuses rather than fabricates, and verification refuses every
# forgery it can name. Provenance (who uploaded the artifact) is the
# workflow's job and is pinned by the workflow-shape test above.
# --------------------------------------------------------------------------- #
def _scratch_git_checkout(tmp_path):
    repo = tmp_path / "scratch-repo"
    repo.mkdir()
    env = {**os.environ,
           "GIT_AUTHOR_NAME": "gate", "GIT_AUTHOR_EMAIL": "gate@test",
           "GIT_COMMITTER_NAME": "gate", "GIT_COMMITTER_EMAIL": "gate@test"}

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, env=env,
                       capture_output=True, text=True, timeout=60)

    git("init", "-q")
    (repo / "f.txt").write_text("v1\n", encoding="utf-8")
    git("add", "f.txt")
    git("commit", "-q", "-m", "v1")
    return repo


def test_checkout_tree_identity_reports_the_committed_tree(tmp_path):
    g = _load_runner()
    repo = _scratch_git_checkout(tmp_path)

    tree, head, problem = g.checkout_tree_identity(repo)

    assert problem == ""
    assert g._HEX40.fullmatch(tree) and g._HEX40.fullmatch(head)
    expect = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"],
        capture_output=True, text=True, timeout=60, check=True,
    ).stdout.strip()
    assert tree == expect


def test_checkout_tree_identity_refuses_dirty_and_untracked_worktrees(tmp_path):
    """The suites run on the WORKING tree, so anything beyond the committed
    tree means the tree hash does not name what was tested. Both a modified
    tracked file and a fresh untracked file must refuse."""
    g = _load_runner()
    repo = _scratch_git_checkout(tmp_path)

    (repo / "f.txt").write_text("v2\n", encoding="utf-8")
    tree, head, problem = g.checkout_tree_identity(repo)
    assert (tree, head) == ("", "")
    assert "differs from HEAD" in problem

    subprocess.run(["git", "-C", str(repo), "checkout", "--", "f.txt"],
                   check=True, capture_output=True, timeout=60)
    (repo / "untracked.txt").write_text("x\n", encoding="utf-8")
    tree, head, problem = g.checkout_tree_identity(repo)
    assert (tree, head) == ("", "")
    assert "differs from HEAD" in problem


def test_checkout_tree_identity_refuses_a_non_git_directory(tmp_path):
    g = _load_runner()
    plain = tmp_path / "not-a-repo"
    plain.mkdir()

    tree, head, problem = g.checkout_tree_identity(plain)

    assert (tree, head) == ("", "")
    assert "not a usable git checkout" in problem


def test_emit_gate_proof_writes_a_bound_schema2_document(tmp_path):
    g = _load_runner()
    repo = _scratch_git_checkout(tmp_path)
    out = tmp_path / "proofs" / "gate-proof.json"

    problem = g.emit_gate_proof(out, fingerprint="f" * 64, total=5, repo=repo)

    assert problem == ""
    data = __import__("json").loads(out.read_text(encoding="utf-8"))
    tree, head, _ = g.checkout_tree_identity(repo)
    assert data["schema"] == 2
    assert data["kind"] == "leaf-gate-proof"
    assert data["tree"] == tree
    assert data["head_sha"] == head
    assert data["catalog_fingerprint"] == "f" * 64
    assert data["total_suites"] == 5
    # No suite_statuses given: EVERY registered audit suite still gets an
    # entry, with status MISSING. An omitted entry was the fail-open hole
    # (verify_gate_proof requires a PASS for every registered audit suite, so
    # "absent" would have read as "nothing to refuse"). A MISSING entry can
    # never carry a lockfile blob sha, so it can never be a transitivity
    # ancestor either.
    audit_ids = [x.id for x in g.build_suites() if x.kind == "npm-audit"]
    assert [e["id"] for e in data["audit_suites"]] == audit_ids
    assert {e["status"] for e in data["audit_suites"]} == {"MISSING"}
    assert all("lockfile_blob_sha" not in e for e in data["audit_suites"])


def test_emit_gate_proof_records_audit_suite_status_and_blob_sha_only_for_pass(
        tmp_path, monkeypatch):
    """audit_suites carries ONLY kind='npm-audit' suites (never the other
    ~200), and only a PASS entry gets a lockfile_blob_sha — an UNAVAILABLE
    entry is recorded honestly with no fresh sha, so it can never itself
    serve as a future transitivity ancestor (see the schema-2 header note)."""
    g = _load_runner()
    repo = _scratch_git_checkout(tmp_path)
    stubs = [
        g.Suite("stub-audit", "stub audit", "npm-audit", g.HARNESS,
                [sys.executable, "-c", "pass"], None),
        g.Suite("stub-audit-down", "stub audit down", "npm-audit", g.HARNESS,
                [sys.executable, "-c", "pass"], None),
        g.Suite("stub-plain", "stub plain", "pytest", SCRIPTS,
                [sys.executable, "-c", "pass"], 1),
    ]
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    out = tmp_path / "gate-proof.json"
    want_sha = g._lockfile_blob_sha(g.HARNESS)

    problem = g.emit_gate_proof(
        out, fingerprint="f" * 64, total=3, repo=repo,
        suite_statuses={"stub-audit": "PASS", "stub-audit-down": "UNAVAILABLE",
                        "stub-plain": "PASS"})

    assert problem == ""
    data = __import__("json").loads(out.read_text(encoding="utf-8"))
    audit_by_id = {e["id"]: e for e in data["audit_suites"]}
    assert set(audit_by_id) == {"stub-audit", "stub-audit-down"}   # never stub-plain
    assert audit_by_id["stub-audit"] == {"id": "stub-audit", "status": "PASS",
                                         "lockfile_blob_sha": want_sha}
    assert audit_by_id["stub-audit-down"] == {"id": "stub-audit-down",
                                              "status": "UNAVAILABLE"}
    assert "lockfile_blob_sha" not in audit_by_id["stub-audit-down"]


def test_emit_gate_proof_refuses_rather_than_fabricates(tmp_path):
    g = _load_runner()
    repo = _scratch_git_checkout(tmp_path)
    (repo / "f.txt").write_text("dirty\n", encoding="utf-8")
    out = tmp_path / "gate-proof.json"

    problem = g.emit_gate_proof(out, fingerprint="f" * 64, total=5, repo=repo)

    assert "differs from HEAD" in problem
    assert not out.exists(), "a refused emission must write nothing"


def test_verify_gate_proof_accepts_its_own_emission(tmp_path, capsys):
    """Round trip through the REAL catalog fingerprint: the proof a green
    fan-in emits is exactly the proof the probe and the reuse-path fan-in
    accept."""
    g = _load_runner()
    repo = _scratch_git_checkout(tmp_path)
    fingerprint = g.catalog_fingerprint(g.build_suites())
    out = tmp_path / "gate-proof.json"
    assert g.emit_gate_proof(
        out, fingerprint=fingerprint, total=1, repo=repo,
        # Emission now REFUSES without a PASS for every registered audit
        # suite, so a round trip must supply them.
        suite_statuses={s.id: "PASS" for s in g.build_suites()
                        if s.kind == "npm-audit"}) == ""
    tree, _, _ = g.checkout_tree_identity(repo)

    rc = g.verify_gate_proof(out, tree)

    assert rc == 0
    assert "VERIFIED: gate proof binds tree" in capsys.readouterr().out


def test_verify_gate_proof_refuses_every_forgery(tmp_path, capsys):
    """Each mutation is one lie the skip path must not honor. All must refuse
    with a NAMED reason, and the accept case above proves the base document is
    otherwise sound (so each refusal is caused by its mutation alone)."""
    import json as _json
    g = _load_runner()
    repo = _scratch_git_checkout(tmp_path)
    fingerprint = g.catalog_fingerprint(g.build_suites())
    base_path = tmp_path / "gate-proof.json"
    assert g.emit_gate_proof(
        base_path, fingerprint=fingerprint, total=1, repo=repo) == ""
    tree, _, _ = g.checkout_tree_identity(repo)
    base = _json.loads(base_path.read_text(encoding="utf-8"))

    def refuse(expect_tree, fragment, mutate=None):
        doc = _json.loads(_json.dumps(base))
        if mutate is not None:
            mutate(doc)
        p = tmp_path / "mutated.json"
        p.write_text(_json.dumps(doc), encoding="utf-8")
        rc = g.verify_gate_proof(p, expect_tree)
        out = capsys.readouterr().out
        assert rc == 1, (fragment, out)
        assert fragment in out, (fragment, out)

    # The consumer asked about a DIFFERENT tree than the proof binds.
    refuse("0" * 40, "bound to tree")
    # A non-hex expectation is a caller bug, never a pass.
    refuse("HEAD", "must be a 40-hex git tree id")
    # Wrong document type / schema.
    refuse(tree, "not a schema-2 leaf-gate-proof",
           lambda d: d.update(kind="something-else"))
    refuse(tree, "not a schema-2 leaf-gate-proof",
           lambda d: d.update(schema=1))
    # A proof whose own tree field is garbage.
    refuse(tree, "no 40-hex tree", lambda d: d.update(tree="not-hex"))
    # A proof for the right tree but a different catalog: same tree hash with
    # a different catalog should be impossible, so reuse is refused.
    refuse(tree, "catalog fingerprint differs",
           lambda d: d.update(catalog_fingerprint="0" * 64))
    refuse(tree, "catalog fingerprint differs",
           lambda d: d.pop("catalog_fingerprint"))
    # round-1 blocker 2, requirement 1: a proof minted while (or laundered
    # from) a registry outage must never be reused as a green skip, even
    # though its tree and catalog fingerprint both check out.
    refuse(tree, "PASS for every audit suite",
           lambda d: d.update(audit_suites=[
               {"id": "harness-audit-high", "status": "UNAVAILABLE"}]))
    # ...and the same refusal covers an audit suite that is simply absent,
    # which is what an evidence-free proof looks like.
    refuse(tree, "PASS for every audit suite",
           lambda d: d.update(audit_suites=[]))

    # Unreadable file.
    missing = tmp_path / "missing.json"
    rc = g.verify_gate_proof(missing, tree)
    out = capsys.readouterr().out
    assert rc == 1 and "unreadable proof file" in out
    garbage = tmp_path / "garbage.json"
    garbage.write_text("{not json", encoding="utf-8")
    rc = g.verify_gate_proof(garbage, tree)
    out = capsys.readouterr().out
    assert rc == 1 and "unreadable proof file" in out


@pytest.fixture(scope="module")
def _emitted_proof_template(tmp_path_factory):
    g = _load_runner()
    root = tmp_path_factory.mktemp("emitted-proof-template")
    repo = _scratch_git_checkout(root)
    out = root / "gate-proof.json"
    suites = g.build_suites()
    assert g.emit_gate_proof(
        out, fingerprint=g.catalog_fingerprint(suites), total=1,
        repo=repo, suite_statuses={s.id: "PASS" for s in suites
                                  if s.kind == "npm-audit"}) == ""
    tree, _, _ = g.checkout_tree_identity(repo)
    return tree, json.loads(out.read_text(encoding="utf-8"))


def _emitted_proof_for_mode_tests(tmp_path, template):
    g = _load_runner()
    tree, base_data = template
    out = tmp_path / "gate-proof.json"
    return g, out, tree, copy.deepcopy(base_data)


def _wellformed_reused_from():
    return {
        "project": "leaf-ci-leaf-web-demo",
        "source_revision": "a" * 40,
        "builds": [f"leaf-ci-leaf-web-demo:00000000-0000-4000-a000-{i:012x}"
                   for i in range(3)],
        "result_sha256": [f"{i:064x}" for i in range(3)],
        "receipt_sha256": [f"{i:064x}" for i in range(3, 6)],
    }


@pytest.mark.parametrize("allow_device", [False, True])
def test_verify_gate_proof_accepts_a_wellformed_reused_proof(tmp_path, capsys, allow_device, _emitted_proof_template):
    g, out, tree, data = _emitted_proof_for_mode_tests(tmp_path, _emitted_proof_template)
    data.update(mode="reused", reused_from=_wellformed_reused_from())
    out.write_text(json.dumps(data), encoding="utf-8")

    assert g.verify_gate_proof(out, tree, allow_device_verdict=allow_device) == 0
    assert "VERIFIED mode: reused from 3 CI builds" in capsys.readouterr().out


@pytest.mark.parametrize("allow_device", [False, True])
def test_verify_gate_proof_keeps_mode_run_and_absent_unchanged(tmp_path, capsys, allow_device, _emitted_proof_template):
    g, out, tree, data = _emitted_proof_for_mode_tests(tmp_path, _emitted_proof_template)
    for explicit_mode in (False, True):
        if explicit_mode:
            data["mode"] = "run"
        out.write_text(json.dumps(data), encoding="utf-8")

        assert g.verify_gate_proof(out, tree, allow_device_verdict=allow_device) == 0
        output = capsys.readouterr().out
        assert "VERIFIED: gate proof binds tree" in output
        assert "VERIFIED mode: run" in output


@pytest.mark.parametrize("mutate", [
    pytest.param(lambda d: d.update(mode="skipped"), id="unknown-mode"),
    pytest.param(lambda d: d.pop("reused_from"), id="missing-donor"),
    pytest.param(lambda d: d["reused_from"].update(project="other-project"),
                 id="wrong-project"),
    pytest.param(lambda d: d["reused_from"].update(source_revision="a" * 39),
                 id="short-revision"),
    pytest.param(lambda d: d["reused_from"].update(source_revision="A" * 40),
                 id="uppercase-revision"),
    pytest.param(lambda d: d["reused_from"].update(builds=[]), id="zero-builds"),
    pytest.param(lambda d: d["reused_from"].update(
        builds=[f"leaf-ci-leaf-web-demo:00000000-0000-4000-a000-{i:012x}"
                for i in range(9)]), id="nine-builds"),
    pytest.param(lambda d: d["reused_from"]["builds"].__setitem__(
        1, d["reused_from"]["builds"][0]), id="duplicate-build"),
    pytest.param(lambda d: d["reused_from"]["builds"].__setitem__(
        0, "other-project:00000000-0000-4000-a000-000000000000"),
        id="other-project-build"),
    pytest.param(lambda d: d["reused_from"]["builds"].__setitem__(
        0, "leaf-ci-leaf-web-demo:not-a-uuid"), id="non-uuid-build"),
    pytest.param(lambda d: d["reused_from"]["result_sha256"].pop(),
                 id="short-result-list"),
    pytest.param(lambda d: d["reused_from"]["receipt_sha256"].__setitem__(
        0, "z" * 64), id="non-hex-receipt"),
    pytest.param(lambda d: d["reused_from"].update(extra="unexpected"),
                 id="extra-donor-key"),
    pytest.param(lambda d: d["reused_from"].update(builds=None),
                 id="null-builds"),
    pytest.param(lambda d: d["reused_from"]["builds"].__setitem__(0, []),
                 id="non-string-build"),
    pytest.param(lambda d: d["reused_from"].update(result_sha256=None),
                 id="null-result-list"),
    pytest.param(lambda d: d["reused_from"]["receipt_sha256"].__setitem__(0, None),
                 id="non-string-receipt"),
])
def test_verify_gate_proof_refuses_malformed_reused_proofs(tmp_path, capsys, mutate, _emitted_proof_template):
    g, out, tree, data = _emitted_proof_for_mode_tests(tmp_path, _emitted_proof_template)
    data.update(mode="reused", reused_from=_wellformed_reused_from())
    mutate(data)
    out.write_text(json.dumps(data), encoding="utf-8")

    assert g.verify_gate_proof(out, tree) == 1
    assert capsys.readouterr().out.startswith("NOT VERIFIED:")


@pytest.mark.parametrize("reused_from", [
    None, [], "x", {"builds": None},
    {key: None for key in ("project", "source_revision", "builds",
                           "result_sha256", "receipt_sha256")},
])
def test_reused_from_problem_never_raises(reused_from):
    g = _load_runner()

    problem = g.reused_from_problem(reused_from)

    assert isinstance(problem, str) and problem


def _device_verdict_gate_proof(coverage="selected"):
    shard_total = 3 if coverage == "selected" else 6
    return {
        "schema": 2, "kind": "leaf-gate-proof", "tree": "b" * 40,
        "mode": "device-verdict", "coverage": coverage,
        "device_verdict": {
            "bucket": "device-verdicts", "version_id": "version-1", "sha256": "c" * 64,
            "key": "forge-ci-relay/device-verdicts/v1/LEAF-Solar-Design/leaf-web-demo/"
                   + "a" * 40 + "/dv-0123456789abcdef.json",
            "repository": "LEAF-Solar-Design/leaf-web-demo", "head_sha": "a" * 40,
            "run_id": "dv-0123456789abcdef", "verdict_schema": "leaf.forge-ci.device-verdict.v1",
            "mode": coverage, "state": "success", "shard_total": shard_total,
            "shards": [{"shard": i, "run_id": f"dv-{i:016x}", "state": "success"}
                       for i in range(shard_total)],
        },
    }


@pytest.mark.parametrize("allowed", [False, True])
@pytest.mark.parametrize("coverage", ["selected", "full"])
def test_device_verdict_gate_proof_cli_requires_allow_device(tmp_path, monkeypatch, capsys, allowed, coverage):
    g = _load_runner()
    data = _device_verdict_gate_proof(coverage)
    proof = tmp_path / "gate-proof.json"
    proof.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["run-all-gates.py", "--verify-gate-proof", str(proof),
                                    "--expect-tree", data["tree"]]
                        + (["--allow-device-verdict"] if allowed else []))
    # Device proofs must never depend on or imply the suite catalog's results.
    monkeypatch.setattr(g, "build_suites", lambda: pytest.fail("device proof consulted catalog"))
    assert g.main() == (0 if allowed else 1)
    output = capsys.readouterr().out
    if allowed:
        assert output == f"VERIFIED mode: device-verdict coverage={coverage}\n"
    else:
        assert output == "NOT VERIFIED: unknown proof mode 'device-verdict'; only run and reused are accepted\n"


@pytest.mark.parametrize("path,value,reason", [
    (("schema",), 2.0, "schema"),
    (("kind",), "other", "schema-2"),
    (("tree",), "c" * 40, "bound to tree"),
    (("tree",), 42, "40-hex tree"),
    (("coverage",), "unknown", "coverage"),
    (("device_verdict",), [], "object"),
    (("device_verdict", "extra"), "unknown", "extra"),
    (("extra",), "unknown", "extra"),
    (("audit_suites",), [], "audit_suites"),
    (("total_suites",), 1, "total_suites"),
    (("results",), [], "results"),
    (("suites",), [], "suites"),
    (("reused_from",), {}, "reused_from"),
    (("device_verdict", "bucket"), "", "bucket"),
    (("device_verdict", "version_id"), None, "version_id"),
    (("device_verdict", "sha256"), "z" * 64, "sha256"),
    (("device_verdict", "key"), "wrong/path", "key"),
    (("device_verdict", "repository"), "other/repo", "repository"),
    (("device_verdict", "head_sha"), "d" * 40, "head_sha"),
    (("device_verdict", "run_id"), "dv-ffffffffffffffff", "run_id"),
    (("device_verdict", "verdict_schema"), "other", "verdict_schema"),
    (("device_verdict", "mode"), "full", "mode"),
    (("device_verdict", "state"), "failure", "state"),
    (("device_verdict", "shard_total"), 2, "shard_total"),
    (("device_verdict", "shard_total"), 0, "shard_total"),
    (("device_verdict", "shard_total"), True, "shard_total"),
    (("device_verdict", "shard_total"), 2.0, "shard_total"),
    (("device_verdict", "shards"), [], "shard_total"),
    (("device_verdict", "shards"), {}, "shards"),
    (("device_verdict", "shards", 1), None, "entry"),
    (("device_verdict", "shards", 1, "shard"), 0, "indices"),
    (("device_verdict", "shards", 1, "shard"), 3, "indices"),
    (("device_verdict", "shards", 1, "shard"), True, "indices"),
    (("device_verdict", "shards", 1, "state"), "failure", "success"),
    (("device_verdict", "shards", 1, "run_id"), "bad", "run_id"),
    (("device_verdict", "shards", 1, "extra"), True, "entry"),
])
def test_device_verdict_gate_proof_refuses_mutations(tmp_path, capsys, path, value, reason):
    g = _load_runner()
    data = _device_verdict_gate_proof()
    target = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    proof = tmp_path / "gate-proof.json"
    proof.write_text(json.dumps(data), encoding="utf-8")
    assert g.verify_gate_proof(proof, "b" * 40, allow_device_verdict=True) == 1
    output = capsys.readouterr().out
    assert output.startswith("NOT VERIFIED: ") and reason in output


@pytest.mark.parametrize("section,key", [
    *[((), key) for key in _device_verdict_gate_proof()],
    *[(("device_verdict",), key) for key in _device_verdict_gate_proof()["device_verdict"]],
    *[(("device_verdict", "shards", 0), key) for key in ("shard", "run_id", "state")],
])
def test_device_verdict_gate_proof_refuses_missing_fields(tmp_path, capsys, section, key):
    g = _load_runner()
    data = _device_verdict_gate_proof()
    target = data
    for part in section:
        target = target[part]
    del target[key]
    proof = tmp_path / "gate-proof.json"
    proof.write_text(json.dumps(data), encoding="utf-8")
    assert g.verify_gate_proof(proof, "b" * 40, allow_device_verdict=True) == 1
    assert capsys.readouterr().out.startswith("NOT VERIFIED: ")


@pytest.mark.parametrize("coverage,mode", [("full", "selected"), ("selected", "full")])
def test_device_verdict_gate_proof_refuses_coverage_mode_mismatch(tmp_path, capsys, coverage, mode):
    g = _load_runner()
    data = _device_verdict_gate_proof(coverage)
    data["device_verdict"]["mode"] = mode
    proof = tmp_path / "gate-proof.json"
    proof.write_text(json.dumps(data), encoding="utf-8")
    assert g.verify_gate_proof(proof, data["tree"], allow_device_verdict=True) == 1
    assert f"device_verdict.mode must be {coverage}" in capsys.readouterr().out


@pytest.mark.parametrize("total", [1, 2, 3])
def test_device_verdict_gate_proof_accepts_selected_one_to_three_shards(tmp_path, capsys, total):
    # The device CI registry sets the selected shard count; 1 shard is a valid PR run.
    g = _load_runner()
    data = _device_verdict_gate_proof("selected")
    data["device_verdict"]["shard_total"] = total
    data["device_verdict"]["shards"] = data["device_verdict"]["shards"][:total]
    proof = tmp_path / "gate-proof.json"
    proof.write_text(json.dumps(data), encoding="utf-8")
    assert g.verify_gate_proof(proof, data["tree"], allow_device_verdict=True) == 0
    assert capsys.readouterr().out == "VERIFIED mode: device-verdict coverage=selected\n"


@pytest.mark.parametrize("total", [0, 4, 6, -1, True, 1.0, "1"])
def test_device_verdict_gate_proof_refuses_selected_outside_one_to_three(tmp_path, capsys, total):
    g = _load_runner()
    data = _device_verdict_gate_proof("selected")
    data["device_verdict"]["shard_total"] = total
    if type(total) is int and total > 0:
        data["device_verdict"]["shards"] = [{"shard": i, "run_id": f"dv-{i:016x}", "state": "success"}
                                            for i in range(total)]
    proof = tmp_path / "gate-proof.json"
    proof.write_text(json.dumps(data), encoding="utf-8")
    assert g.verify_gate_proof(proof, data["tree"], allow_device_verdict=True) == 1
    assert "shard_total must be integer 1 to 3 for coverage selected" in capsys.readouterr().out


def test_device_verdict_gate_proof_refuses_selected_with_failed_single_shard(tmp_path, capsys):
    g = _load_runner()
    data = _device_verdict_gate_proof("selected")
    data["device_verdict"]["shard_total"] = 1
    data["device_verdict"]["shards"] = [{"shard": 0, "run_id": "dv-0000000000000000", "state": "failure"}]
    proof = tmp_path / "gate-proof.json"
    proof.write_text(json.dumps(data), encoding="utf-8")
    assert g.verify_gate_proof(proof, data["tree"], allow_device_verdict=True) == 1
    assert "state must be success" in capsys.readouterr().out


def test_device_verdict_gate_proof_refuses_full_with_three_shards(tmp_path, capsys):
    g = _load_runner()
    data = _device_verdict_gate_proof("full")
    data["device_verdict"]["shard_total"] = 3
    data["device_verdict"]["shards"] = data["device_verdict"]["shards"][:3]
    proof = tmp_path / "gate-proof.json"
    proof.write_text(json.dumps(data), encoding="utf-8")
    assert g.verify_gate_proof(proof, data["tree"], allow_device_verdict=True) == 1
    assert "shard_total must be integer 6 for coverage full" in capsys.readouterr().out


@pytest.mark.parametrize("coverage", ["selected", "full"])
def test_device_verdict_gate_proof_refuses_missing_shard(tmp_path, capsys, coverage):
    g = _load_runner()
    data = _device_verdict_gate_proof(coverage)
    data["device_verdict"]["shards"].pop()
    proof = tmp_path / "gate-proof.json"
    proof.write_text(json.dumps(data), encoding="utf-8")
    assert g.verify_gate_proof(proof, data["tree"], allow_device_verdict=True) == 1
    assert "shard_total" in capsys.readouterr().out


def test_proof_cli_rejects_incoherent_flag_combinations(tmp_path):
    """Same silence class as the shard CLI guards: each of these would
    otherwise answer a different question than the one typed. All must exit 2
    running nothing."""
    proof = tmp_path / "gate-proof.json"
    proof.write_text("{}", encoding="utf-8")
    cases = (
        ["--allow-device-verdict"],
        ["--verify-gate-proof", str(proof)],                      # no tree
        ["--expect-tree", "0" * 40],                              # no proof
        ["--emit-proof", str(tmp_path / "out.json")],             # no fan-in
        ["--verify-gate-proof", str(proof), "--expect-tree", "0" * 40,
         "--shard-count", "2", "--shard-index", "0"],             # mixed modes
        ["--verify-gate-proof", str(proof), "--expect-tree", "0" * 40,
         "--verify-shard-results", str(tmp_path)],                # mixed modes
        ["--verify-gate-proof", str(proof), "--expect-tree", "0" * 40,
         "--emit-proof", str(tmp_path / "out.json")],             # mixed modes
    )
    for extra in cases:
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "run-all-gates.py"),
             "--log-dir", str(tmp_path)] + extra,
            cwd=str(REPO), capture_output=True, text=True, timeout=300,
            encoding="utf-8", errors="replace",
        )
        assert proc.returncode == 2, (extra, proc.stdout + proc.stderr)
        assert "GATE SCOREBOARD" not in proc.stdout, extra


def test_fanin_emits_proof_only_on_a_proven_gate(tmp_path, monkeypatch, capsys):
    """The wiring main() adds around verify_shard_results: emission happens
    exactly when the fan-in PROVES the gate, an emission refusal never changes
    the verify exit code, and a red fan-in never emits. emit_gate_proof itself
    is stubbed here (its real behavior is pinned above) so this test drives
    main() without depending on the state of the developer's checkout."""
    g = _load_runner()
    stubs = _shard_stub_suites(g)
    monkeypatch.setattr(g, "build_suites", lambda: stubs)
    _write_shard_files(g, stubs, tmp_path)
    emitted = []

    def fake_emit(path, *, fingerprint, total, repo=None, suite_statuses=None):
        emitted.append((str(path), fingerprint, total, suite_statuses))
        return ""

    monkeypatch.setattr(g, "emit_gate_proof", fake_emit)
    proof_path = tmp_path / "out" / "gate-proof.json"
    monkeypatch.setattr(sys, "argv", [
        "run-all-gates.py", "--verify-shard-results", str(tmp_path),
        "--emit-proof", str(proof_path),
    ])

    rc = g.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert emitted == [(str(proof_path), g.catalog_fingerprint(stubs), len(stubs),
                        {s.id: "PASS" for s in stubs})]
    assert "gate proof emitted" in out

    # A refused emission is reported but the PROVEN verdict stands.
    monkeypatch.setattr(g, "emit_gate_proof",
                        lambda *a, **k: "checkout is dirty")
    rc = g.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert "gate proof NOT emitted (checkout is dirty)" in out

    # A red fan-in must never mint.
    emitted.clear()
    monkeypatch.setattr(g, "emit_gate_proof", fake_emit)
    shard0 = tmp_path / "gate-shard-0" / "gate-result.json"
    import json as _json
    d = _json.loads(shard0.read_text(encoding="utf-8"))
    d["results"][0]["status"] = "FAIL"
    shard0.write_text(_json.dumps(d), encoding="utf-8")
    rc = g.main()
    out = capsys.readouterr().out
    assert rc == 1
    assert emitted == []
    assert "the fan-in did not prove the gate" in out


def test_vitest_skip_in_a_js_family_file_can_be_named_and_allowlisted(tmp_path):
    """A skip in a .test.js/.jsx file must be nameable, not just .test.ts.

    web/ is almost entirely .test.js and .test.jsx, so a ts-only skip pattern
    made every skip there unnameable and tripped the "reported N but named 0"
    rule on a correctly-declared, correctly-allowlisted skip. Regression guard
    for that gap: same shape as the .test.ts case above, JS extension.
    """
    g = _load_runner()
    output = (
        "src/cad/engineWasmHarness.realwasm.test.js (1 test | 1 skipped)\n"
        "Tests 327 passed | 1 skipped\n"
    )
    suite = g.Suite(
        "vitest-js-known-skip", "vitest js known skip", "vitest", SCRIPTS,
        [sys.executable, "-c", f"print({output!r})"], 1,
        allowed_vitest_skips=(("src/cad/engineWasmHarness.realwasm.test.js", 1),),
    )

    result = g.run_suite(suite, tmp_path)

    assert result.status == "PASS", result.note


def test_vitest_skip_in_a_jsx_file_that_is_not_allowlisted_still_fails(tmp_path):
    """Widening the pattern must not weaken the rule: an undeclared skip in a
    JS-family file is now VISIBLE, and therefore must fail as non-allowlisted
    rather than pass unnoticed."""
    g = _load_runner()
    output = (
        "src/projects/states.test.jsx (19 tests | 2 skipped)\n"
        "Tests 17 passed | 2 skipped\n"
    )
    suite = g.Suite(
        "vitest-jsx-undeclared-skip", "vitest jsx undeclared skip", "vitest", SCRIPTS,
        [sys.executable, "-c", f"print({output!r})"], 1,
    )

    result = g.run_suite(suite, tmp_path)

    assert result.status == "FAIL"
    assert "non-allowlisted vitest skip" in result.note


def _write_proof(g, tmp_path, artifact_id, blob, *, status="PASS",
                 suite="harness-audit-high", fingerprint="fp", total=1):
    """A schema-2 proof named the way test-gate.yml names it."""
    import json
    entry = {"id": suite, "status": status}
    if status == "PASS":
        entry["lockfile_blob_sha"] = blob
    doc = {
        "schema": g.GATE_PROOF_SCHEMA,
        "kind": g.GATE_PROOF_KIND,
        "tree": "t" * 40,
        "head_sha": "h" * 40,
        "catalog_fingerprint": fingerprint,
        "total_suites": total,
        "audit_suites": [entry] if entry["status"] != "ABSENT" else [],
    }
    p = tmp_path / f"{artifact_id}.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    return p


def test_the_prior_proof_chosen_is_the_newest_artifact_id_not_the_newest_mtime(tmp_path):
    """test-gate.yml downloads candidates newest-created FIRST and copies them
    in that order, so every mtime is the copy time and mtime order is exactly
    backwards. Written in that same order here, the newest ARTIFACT ID wins."""
    g = _load_runner()
    newest = _write_proof(g, tmp_path, 3000, "1" * 40)   # first written, oldest mtime
    _write_proof(g, tmp_path, 2000, "2" * 40)
    _write_proof(g, tmp_path, 1000, "3" * 40)            # last written, newest mtime
    got = g._newest_proof_with_passed_audit(tmp_path, "harness-audit-high")
    assert got is not None
    assert got[0] == "1" * 40, got
    assert got[1] == str(newest), got


def test_a_prior_proof_that_cannot_be_ranked_is_skipped_not_guessed(tmp_path):
    """A file not named <artifact_id>.json carries no creation order, so it is
    skipped rather than treated as the newest."""
    import json
    g = _load_runner()
    _write_proof(g, tmp_path, 1000, "3" * 40)
    doc = json.loads((tmp_path / "1000.json").read_text(encoding="utf-8"))
    doc["audit_suites"][0]["lockfile_blob_sha"] = "9" * 40
    (tmp_path / "gate-proof-latest.json").write_text(json.dumps(doc), encoding="utf-8")
    got = g._newest_proof_with_passed_audit(tmp_path, "harness-audit-high")
    assert got is not None and got[0] == "3" * 40, got


def test_a_proof_without_a_pass_for_every_audit_suite_is_never_verified(tmp_path, capsys):
    """UNAVAILABLE, MISSING and absent all fail closed: only a PASS entry for
    every registered audit suite makes a proof reusable as a green skip."""
    import json
    g = _load_runner()
    suites = g.build_suites()
    audit_ids = [s.id for s in suites if s.kind == "npm-audit"]
    assert audit_ids, "the catalog must register at least one npm-audit suite"
    fingerprint = g.catalog_fingerprint(suites)
    # verify_gate_proof compares the DOCUMENT's tree against expect_tree; a
    # literal is enough here and keeps the test independent of the worktree
    # state (checkout_tree_identity returns '' on a dirty or unusual tree).
    tree = "a1" * 20
    for block, why in (([], "absent"),
                       ([{"id": audit_ids[0], "status": "UNAVAILABLE"}], "unavailable"),
                       ([{"id": audit_ids[0], "status": "MISSING"}], "missing")):
        doc = {
            "schema": g.GATE_PROOF_SCHEMA,
            "kind": g.GATE_PROOF_KIND,
            "tree": tree,
            "head_sha": "h" * 40,
            "catalog_fingerprint": fingerprint,
            "total_suites": len(suites),
            "audit_suites": block,
        }
        path = tmp_path / f"proof-{why}.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        assert g.verify_gate_proof(path, tree) == 1, why
        assert "PASS for every audit suite" in capsys.readouterr().out, why


def _jobs_catalog(g, count=4):
    return [
        g.Suite(f"pool-{i}", f"pool suite {i}", "pytest", SCRIPTS,
                [sys.executable, "-c",
                 f"import time; time.sleep({0.05 * (count - i)!r}); "
                 "print('2 passed in 0.01s')"], 1)
        for i in range(count)
    ]


def _jobs_main(g, monkeypatch, capsys, tmp_path, flags):
    # Byte-output drills exclude optional nondeterministic nested memory telemetry.
    monkeypatch.delenv("LEAF_GATE_MEM", raising=False)
    monkeypatch.setattr(sys, "argv", [
        "run-all-gates.py", "--log-dir", str(tmp_path), *flags,
    ])
    # Isolate scoreboard output from inherited memory telemetry.
    monkeypatch.delenv("LEAF_GATE_MEM", raising=False)
    rc = g.main()
    return rc, capsys.readouterr().out


def test_jobs_stdout_is_independent_of_memory_completion_order(
        tmp_path, monkeypatch, capsys):
    records = (
        'LEAF_SUITE_MEMORY {"suite_id": "pool-0", "peak_rss_bytes": 1024}',
        'LEAF_SUITE_MEMORY {"suite_id": "pool-1", "peak_rss_bytes": 2048}',
    )
    calls = []

    def main():
        jobs = sys.argv[sys.argv.index("--jobs") + 1]
        order = records if jobs == "1" else records[::-1]
        calls.append((jobs, order))
        if os.environ.get("LEAF_GATE_MEM") == "1":
            for record in order:
                print(record)
        print("ordinary gate output")
        return 7

    g = SimpleNamespace(main=main)
    monkeypatch.setenv("LEAF_GATE_MEM", "1")
    serial = _jobs_main(g, monkeypatch, capsys, tmp_path, ["--jobs", "1"])
    monkeypatch.setenv("LEAF_GATE_MEM", "1")
    parallel = _jobs_main(g, monkeypatch, capsys, tmp_path, ["--jobs", "4"])

    assert calls == [("1", records), ("4", records[::-1])]
    assert serial == (7, "ordinary gate output\n")
    assert parallel == (7, "ordinary gate output\n")


def test_jobs_one_is_byte_identical_to_default_without_starting_threads(
        tmp_path, monkeypatch, capsys):
    g = _load_runner()
    suites = _jobs_catalog(g)
    monkeypatch.setattr(g, "build_suites", lambda: suites)
    # Freeze only reported durations. The real child subprocesses still run.
    monkeypatch.setattr(g, "time", SimpleNamespace(
        perf_counter=lambda: 0.0, strftime=time.strftime))

    def no_pool(*args, **kwargs):
        raise AssertionError("the serial path must not create a thread pool")

    monkeypatch.setattr(g, "ThreadPoolExecutor", no_pool)
    default = _jobs_main(g, monkeypatch, capsys, tmp_path, ["--retry", "0"])
    explicit = _jobs_main(g, monkeypatch, capsys, tmp_path,
                          ["--retry", "0", "--jobs", "1"])
    assert default == explicit
    assert default[0] == 0
    assert "GATE SCOREBOARD" in default[1]
    assert "executed-count drift" in default[1]


def test_jobs_four_keeps_the_same_scoreboard_and_catalog_order(
        tmp_path, monkeypatch, capsys):
    g = _load_runner()
    suites = _jobs_catalog(g)
    monkeypatch.setattr(g, "build_suites", lambda: suites)
    monkeypatch.setattr(g, "time", SimpleNamespace(
        perf_counter=lambda: 0.0, strftime=time.strftime))
    serial = _jobs_main(g, monkeypatch, capsys, tmp_path,
                        ["--retry", "0", "--jobs", "1"])
    parallel = _jobs_main(g, monkeypatch, capsys, tmp_path,
                          ["--retry", "0", "--jobs", "4"])
    assert parallel[0] == serial[0]
    # Ordinary phased runs add completion blocks before the unchanged final rows.
    assert (parallel[1].split("GATE_RESULT", 1)[0]
            + parallel[1][parallel[1].index("  ... "):]) == serial[1]
    assert parallel[0] == 0
    rows = [line for line in parallel[1].splitlines() if line.startswith("pool suite")]
    assert len(rows) == len(suites)
    assert [line.split("  ")[0] for line in rows] == [s.label for s in suites]


def test_jobs_pool_is_concurrent_with_a_bound_that_serial_sleep_cannot_meet(
        tmp_path, monkeypatch):
    g = _load_runner()
    count, delay = 8, 0.75
    suites = _jobs_catalog(g, count)
    rendezvous = threading.Barrier(count)
    lock = threading.Lock()
    active = peak = 0

    def sleeping_suite(suite, log_dir, attempt):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            rendezvous.wait(timeout=10)
            time.sleep(delay)
            return g.Result(suite, "PASS", "2", delay)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(g, "run_suite_guarded", sleeping_suite)
    start = time.monotonic()
    results, attempts = g.run_suites_parallel(suites, tmp_path, count, 0, False)
    elapsed = time.monotonic() - start
    assert all(r.status == "PASS" for r in results)
    assert len(results) == count and peak == count
    assert set(attempts.values()) == {1}
    # Serial sleeping alone costs 6s. Threads need 0.75s, leaving 2.25s of
    # scheduling margin, and the barrier independently proves actual overlap.
    assert elapsed < 3.0, elapsed


def test_jobs_conflicts_are_classified_into_resource_lanes():
    g = _load_runner()
    suites = g.build_suites()
    serial_ids = {s.id for s in suites if g.serial_suite_reason(s)}
    by_id = {s.id: s for s in suites}
    required = {
        "server-nl-router": "authored_tools.json",
        "platform": "PostgreSQL",
        "harness-vitest": "npm/npx",
        "harness-tsc-noemit": "npm/npx",
        "harness-tsc-build": "npm/npx",
        "harness-audit-high": "npm/npx",
        "web-build": "npm/npx",
        "web-link-service-flow": "PostgreSQL",
        "web-demo-gate": "nested runner",
        "studio-walk-regressions": "nested stack",
        "server-sessions-e2e": "harness/dist",
        "server-e2e-golden": "authored",
        "server-dynamic-loader": "authored",
        "server-drawing-authority-postgres": "PostgreSQL",
        "harness-container-smoke": "ports 8130/8150",
    }
    for sid, reason in required.items():
        assert sid in serial_ids, sid
        assert reason in g.serial_suite_reason(by_id[sid]), sid
    for suite in suites:
        if suite.reset_authored or suite.db_gated:
            assert suite.id in serial_ids, suite.id
        if suite.cwd == g.HARNESS or (suite.cwd == g.WEB and suite.id not in g._WEB_SOURCE_READERS):
            assert suite.id in serial_ids, suite.id
    assert "server-checkout-crossproc" not in serial_ids
    prelude, rest = g.plan_parallel_phases(suites)
    assert prelude == [s for s in suites if s.id in g._PRELUDE_WRITERS]
    assert rest == [s for s in suites if s.id not in g._PRELUDE_WRITERS]
    # Every prelude writer is registered, so none silently drops into the lanes.
    assert {s.id for s in prelude} == g._PRELUDE_WRITERS
    assert sorted(s.id for s in [*prelude, *rest]) == sorted(by_id)
    for suite in suites:
        assert bool(g.conflict_resources(suite)) == bool(g.serial_suite_reason(suite)), suite.id
    assert {"web-tree", "harness-tree"} <= g.conflict_resources(by_id["web-link-service-flow"])
    assert "web-link-service-flow" not in g._PRELUDE_WRITERS
    assert "harness-tree" in g.conflict_resources(by_id["scripts-proof-project"])
    assert g.conflict_resources(by_id["studio-walk-regressions"]) == frozenset({"web-tree", "harness-tree"})
    assert "studio-walk-regressions" in {s.id for s in prelude}
    assert g.conflict_resources(by_id["server-backbone"]) == frozenset({"authored-store"})
    for shard in range(1, 7):
        suite = by_id[f"web-vitest-{shard}"]
        resources = g.conflict_resources(suite)
        assert suite.id not in g._WEB_SOURCE_READERS
        assert "npm/npx shares node_modules" in g.serial_suite_reason(suite)
        assert resources == frozenset({"web-vitest"})
        assert "--no-cache" not in suite.argv
        assert suite.argv[-1] == "--maxWorkers=2"
        assert not (g.conflict_resources(by_id["server-backbone"]) & resources)
    assert g.conflict_resources(by_id["web-stage-source-contracts"]) == frozenset({"web-tree", "web-vitest"})
    for suite in suites:
        if "web-vitest" in g.conflict_resources(suite):
            assert suite.kind == "vitest" and suite.cwd == g.WEB, suite.id


def test_web_source_readers_are_registered_read_only_pool_suites():
    g = _load_runner()
    by_id = {suite.id: suite for suite in g.build_suites()}
    scripts = json.loads((g.WEB / "package.json").read_text(encoding="utf-8"))["scripts"]
    assert isinstance(g._WEB_SOURCE_READERS, frozenset)
    assert len(g._WEB_SOURCE_READERS) == 25
    assert g._WEB_SOURCE_READERS
    assert g._WEB_SOURCE_READERS <= by_id.keys()
    # Vite is a server command; Vitest/startVitest is a separate unit runner.
    forbidden = re.compile(r"playwright| dev|build|\bvite\b|serve|preview|install|proof:", re.IGNORECASE)
    for sid in sorted(g._WEB_SOURCE_READERS):
        suite = by_id[sid]
        assert suite.cwd == g.WEB, sid
        assert g.conflict_resources(suite) == frozenset(), sid
        assert g.serial_suite_reason(suite) == "", sid
        command = " ".join(suite.argv)
        executable = str(suite.argv[0]).replace("\\", "/").rsplit("/", 1)[-1].lower()
        if executable in ("npm", "npm.cmd", "npm.exe") and suite.argv[1:2] == ["run"]:
            command += " " + scripts[suite.argv[2]]
        assert not forbidden.search(command), (sid, command)
    for suite in by_id.values():
        if suite.cwd == g.WEB and suite.id not in g._WEB_SOURCE_READERS:
            if suite.id.startswith("web-vitest-"):
                assert g.conflict_resources(suite) == frozenset({"web-vitest"}), suite.id
            elif g.isolated_browser_suite(suite):
                assert g.browser_suite_env(suite) == {"LEAF_GATE_BROWSER_SUITE": suite.id}
                resources = g.conflict_resources(suite)
                assert len(resources) == 1, suite.id
                assert resources <= {"browser-memory-0", "browser-memory-1"}, suite.id
                assert "web-tree" not in resources, suite.id
            else:
                assert "web-tree" in g.conflict_resources(suite), suite.id


@pytest.mark.parametrize("sid", [
    "web-build", "web-demo-gate", "studio-walk-regressions", "web-link-service-flow",
    "web-studio-panels-proof", "web-studio-panels-proof-2", "web-version-restore-proof",
    "web-version-restore-proof-2",
    "web-async-author-stage", "web-ios-ship-surface-proof", "web-lifecycle-panel-proof",
    "web-author-quota-gate", "web-staging-fixes-check", "web-prod-readonly-contract",
    "web-walk-unit",
])
def test_web_writers_browser_proofs_and_nested_runners_keep_web_tree(sid):
    g = _load_runner()
    suite = next(suite for suite in g.build_suites() if suite.id == sid)
    assert sid not in g._WEB_SOURCE_READERS
    if sid == "web-studio-panels-proof":
        expected = [g._npx(), "--no-install", "playwright", "test", "--config",
                    "playwright.config.mjs", "e2e/campaign-panel.spec.mjs",
                    "e2e/recovery-controls.spec.mjs", "e2e/workspace-create-no-prompt.spec.mjs",
                    "e2e/viewer-grid-toggle.spec.mjs", "e2e/studio-ux-regressions.spec.mjs",
                    "--workers=2"]
        assert suite.argv == expected
        assert g._BROWSER_DIRECT_PROOFS[sid] == expected[5:]
        assert g.isolated_browser_suite(suite)
        drifted = g.replace(suite, argv=[*expected[:-1], "--workers=3"])
        assert not g.isolated_browser_suite(drifted)
        assert g.browser_suite_env(drifted) == {}
        assert g.serial_suite_reason(drifted) == "browser resource declaration drift"
    elif sid == "web-studio-panels-proof-2":
        expected = [g._npx(), "--no-install", "playwright", "test", "--config",
                    "playwright.config.mjs", "e2e/project-page-editor.spec.mjs", "--workers=2"]
        assert suite.argv == expected
        assert g._BROWSER_DIRECT_PROOFS[sid] == expected[5:]
        assert g.isolated_browser_suite(suite)
        drifted = g.replace(suite, argv=[*expected[:-1], "--workers=3"])
        assert not g.isolated_browser_suite(drifted)
        assert g.browser_suite_env(drifted) == {}
        assert g.serial_suite_reason(drifted) == "browser resource declaration drift"
    if g.isolated_browser_suite(suite):
        assert g.browser_suite_env(suite) == {"LEAF_GATE_BROWSER_SUITE": sid}
        resources = g.conflict_resources(suite)
        assert len(resources) == 1
        assert resources <= {"browser-memory-0", "browser-memory-1"}
        assert "web-tree" not in resources
    else:
        assert "web-tree" in g.conflict_resources(suite)
        assert g.serial_suite_reason(suite)
        assert {"browser-memory-0", "browser-memory-1"} <= g.lane_resources(suite)


@pytest.mark.parametrize("prelude_slots", [(), (2, 9)])
def test_jobs_phases_partition_every_suite_once_with_all_pool_workers(prelude_slots):
    g = _load_runner()
    suites = _jobs_catalog(g, 12)
    suites[1].reset_authored = True
    suites[3].db_gated = True
    suites[5].argv = ["npm", "test"]
    suites[7].id = "server-backbone"
    for slot, sid in zip(prelude_slots, ("web-build", "server-sessions-e2e")):
        suites[slot].id = sid
    prelude, rest = g.plan_parallel_phases(suites)
    assert [s.id for s in prelude] == [suites[i].id for i in prelude_slots]
    order = {id(s): i for i, s in enumerate(suites)}
    for phase in (prelude, rest):
        indexes = [order[id(s)] for s in phase]
        assert indexes == sorted(indexes)
    all_ids = [s.id for s in prelude] + [s.id for s in rest]
    assert len(all_ids) == len(set(all_ids)) == len(suites)
    assert set(all_ids) == {s.id for s in suites}


def test_jobs_lanes_never_overlap_a_shared_resource_and_never_exceed_jobs(
        tmp_path, monkeypatch):
    g = _load_runner()
    jobs = 3
    suites = _jobs_catalog(g, 12)
    # Prelude: two writers on disjoint build trees.
    suites[0].id, suites[0].cwd, suites[0].argv = "web-build", g.WEB, ["npm", "run", "build"]
    suites[1].id, suites[1].cwd, suites[1].argv = "harness-tsc-build", g.HARNESS, ["npx", "tsc"]
    # Lanes: authored-store (2, 6, 8), web-tree (4), postgres (5, 9), legacy-serial (10).
    suites[2].reset_authored = True
    suites[4].cwd, suites[4].argv = g.WEB, ["npm", "test"]
    suites[5].id = "platform"
    suites[6].reset_authored = True
    suites[8].id = "server-dynamic-loader"
    suites[9].db_gated = True
    suites[10].argv = ["npm", "test"]
    locks = {s.id: g.conflict_resources(s) for s in suites}
    assert locks[suites[2].id] == {"authored-store"} and locks[suites[5].id] == {"postgres"}
    prelude_ids = {s.id for s in suites if s.id in g._PRELUDE_WRITERS}
    assert prelude_ids == {suites[0].id, suites[1].id}
    # Heads of two disjoint lanes must run at the same time. A scheduler that
    # serialises them breaks the barrier on timeout: a red row, never a hang.
    disjoint = threading.Barrier(2)
    disjoint_ids = {suites[2].id, suites[5].id}
    lock = threading.Lock()
    active = peak = 0
    holders: dict = {}
    overlap = []
    starts = []
    events = []

    def tracked_suite(suite, log_dir, retry):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            events.append((suite.id, "start"))
            starts.append(suite.id)
            for name in locks[suite.id]:
                if holders.get(name):
                    overlap.append((name, holders[name], suite.id))
                holders[name] = suite.id
        try:
            if suite.id in disjoint_ids:
                disjoint.wait(timeout=5)
            time.sleep(0.02)
            return g.Result(suite, "PASS", "2", 0.02), 1
        finally:
            with lock:
                events.append((suite.id, "end"))
                active -= 1
                for name in locks[suite.id]:
                    holders[name] = None

    monkeypatch.setattr(g, "_run_parallel_suite", tracked_suite)
    results, _ = g.run_suites_parallel(suites, tmp_path, jobs, 0, False)
    assert [r.suite.id for r in results] == [s.id for s in suites]
    assert all(r.status == "PASS" for r in results), [r.note for r in results]
    assert 2 <= peak <= jobs
    assert overlap == []
    for name in set().union(*locks.values()):
        catalog = [s.id for s in suites if name in locks[s.id]]
        assert [sid for sid in starts if name in locks[sid]] == catalog, name
    last_prelude_end = max(i for i, (sid, event) in enumerate(events)
                           if sid in prelude_ids and event == "end")
    first_rest_start = min(i for i, (sid, event) in enumerate(events)
                           if sid not in prelude_ids and event == "start")
    assert last_prelude_end < first_rest_start


def test_web_vitest_shards_run_beside_the_web_tree_chain_one_at_a_time(tmp_path, monkeypatch):
    g = _load_runner()
    chain = [g.Suite(f"web-chain-{i}", f"web chain {i}", "script", g.WEB, ["npm", "test"], None)
             for i in range(3)]
    shards = [g.Suite(f"web-vitest-{i}", f"web vitest {i}", "vitest", g.WEB,
                      ["npm", "run", "test:unit"], 1) for i in range(1, 4)]
    suites = chain + shards
    locks = {s.id: g.conflict_resources(s) for s in suites}
    assert all(locks[s.id] == frozenset({"web-tree"}) for s in chain)
    assert all(locks[s.id] == frozenset({"web-vitest"}) for s in shards)
    # The first chain suite and the first shard must run at the same time. A
    # scheduler that keeps them on one chain breaks the barrier: a red row, never a hang.
    beside = threading.Barrier(2)
    guard = threading.Lock()
    active: set = set()
    vitest_overlap = []

    def tracked_suite(suite, log_dir, retry):
        with guard:
            if suite.id.startswith("web-vitest-") and any(
                    other.startswith("web-vitest-") for other in active):
                vitest_overlap.append(suite.id)
            active.add(suite.id)
        try:
            if suite.id in ("web-chain-0", "web-vitest-1"):
                beside.wait(timeout=5)
            time.sleep(0.05)
            return g.Result(suite, "PASS", "1", 0.05), 1
        finally:
            with guard:
                active.discard(suite.id)

    monkeypatch.setattr(g, "_run_parallel_suite", tracked_suite)
    results, _ = g.run_suites_parallel(suites, tmp_path, 4, 0, False)
    assert [r.suite.id for r in results] == [s.id for s in suites]
    assert all(r.status == "PASS" for r in results), [r.note for r in results]
    assert vitest_overlap == []


def test_conflict_resources_maps_each_rule_to_its_lock(monkeypatch):
    g = _load_runner()

    def stub(sid="stub", cwd=SCRIPTS, argv=None, **flags):
        return g.Suite(sid, sid, "script", cwd,
                       argv or [sys.executable, "-c", "pass"], None, **flags)

    assert g.conflict_resources(stub()) == frozenset()
    # The override table wins over the generic rules.
    assert g.conflict_resources(stub("web-link-service-flow", g.WEB, ["npx", "playwright"])) \
        == {"web-tree", "harness-tree", "link-flow-ports"}
    assert g.conflict_resources(stub("web-link-service-flow", g.WEB, ["npx", "playwright"], uses_database=True)) \
        == {"web-tree", "harness-tree", "link-flow-ports", "postgres"}
    assert g.conflict_resources(stub("server-sessions-e2e", g.SERVER)) == {"harness-tree"}
    assert g.conflict_resources(stub("web-demo-gate", g.REPO, ["bash"])) == {"web-tree"}
    assert g.conflict_resources(stub("harness-container-smoke", g.REPO)) \
        == {"compose-8130-8150"}
    assert g.conflict_resources(stub(reset_authored=True)) == {"authored-store"}
    assert g.conflict_resources(stub(db_gated=True)) == {"postgres"}
    assert g.conflict_resources(stub("server-backbone", g.SERVER)) == {"authored-store"}
    assert g.conflict_resources(stub("platform", g.REPO_PARENT)) == {"postgres"}
    assert g.conflict_resources(stub("w", g.WEB, ["npm", "test"])) == {"web-tree"}
    assert g.conflict_resources(stub("h", g.HARNESS, ["npx", "tsc"])) == {"harness-tree"}
    # A serial reason no rule recognises shares one lock instead of running free.
    assert g.conflict_resources(stub("elsewhere", g.REPO, ["npm", "test"])) == {"legacy-serial"}
    monkeypatch.setitem(g._SERIAL_SUITE_REASONS, "mystery", "some new shared thing")
    assert g.conflict_resources(stub("mystery", g.SERVER)) == {"legacy-serial"}


def test_lane_priority_runs_a_long_resource_chain_ahead_of_a_short_pool_suite(
        tmp_path, monkeypatch):
    g = _load_runner()
    suites = _jobs_catalog(g, 4)
    for suite in suites[1:]:
        suite.reset_authored = True
    for suite in suites:
        monkeypatch.setitem(g._MEASURED_EST_S, suite.id, 3.0)
    monkeypatch.setitem(g._MEASURED_EST_S, suites[0].id, 5.0)
    starts = []

    def recorded_suite(suite, log_dir, retry):
        starts.append(suite.id)
        return g.Result(suite, "PASS", "2", 0.0), 1

    monkeypatch.setattr(g, "_run_parallel_suite", recorded_suite)
    completed, state = {}, {"stopped_after": None}
    g.run_lanes(suites, tmp_path, 1, 0, False, completed, state)
    # Chain priorities 9 and 6 beat the pool suite's 5; the chain tail's 3 does not.
    assert starts == [suites[1].id, suites[2].id, suites[0].id, suites[3].id]
    assert set(completed) == {s.id for s in suites}
    assert state["stopped_after"] is None


def test_jobs_red_and_spawn_retry_keep_the_verdict_rows_and_flaked_callout(
        tmp_path, monkeypatch, capsys):
    import json
    g = _load_runner()
    suites = _jobs_catalog(g)
    suites[1].reset_authored = True
    suites[3].reset_authored = True
    monkeypatch.setattr(g, "AUTHORED_TOOLS", tmp_path / "authored.json")
    g.AUTHORED_TOOLS.write_text('{"tools": []}\n', encoding="utf-8")
    suites[2].argv = [sys.executable, "-c", "print('1 failed in 0.01s'); exit(1)"]
    monkeypatch.setattr(g, "build_suites", lambda: suites)
    monkeypatch.setenv("LEAF_GATE_FAULT_INJECT", f"{suites[1].id}:spawn")
    monkeypatch.setattr(g, "time", SimpleNamespace(
        perf_counter=lambda: 0.0, strftime=time.strftime))
    result_file = tmp_path / "result.json"
    flags = ["--retry", "1", "--result-json", str(result_file)]
    serial = _jobs_main(g, monkeypatch, capsys, tmp_path, [*flags, "--jobs", "1"])
    serial_json = json.loads(result_file.read_text(encoding="utf-8"))
    parallel = _jobs_main(g, monkeypatch, capsys, tmp_path, [*flags, "--jobs", "4"])
    assert parallel[0] == serial[0]
    # Ordinary phased runs add completion blocks before the unchanged final rows.
    assert (parallel[1].split("GATE_RESULT", 1)[0]
            + parallel[1][parallel[1].index("  ... "):]) == serial[1]
    assert parallel[0] == 1
    data = json.loads(result_file.read_text(encoding="utf-8"))
    assert data == serial_json
    assert [r["id"] for r in data["results"]] == [s.id for s in suites]
    assert [r["status"] for r in data["results"]] == ["PASS", "PASS", "FAIL", "PASS"]
    assert [r["attempts"] for r in data["results"]] == [1, 2, 2, 1]
    assert "FLAKED (passed only on retry" in parallel[1]
    assert "FAIL after 2 attempts" in parallel[1]
    assert (tmp_path / f"{suites[1].id}.retry1.log").exists()


@pytest.mark.parametrize("value", ["0", "17", "x"])
def test_jobs_invalid_bound_exits_two_before_any_suite_or_log_directory(
        tmp_path, monkeypatch, capsys, value):
    g = _load_runner()

    def never_build():
        raise AssertionError("invalid --jobs must be refused before catalog construction")

    monkeypatch.setattr(g, "build_suites", never_build)
    logs = tmp_path / "not-created"
    monkeypatch.setattr(sys, "argv", [
        "run-all-gates.py", "--log-dir", str(logs), "--jobs", value,
    ])
    with pytest.raises(SystemExit) as error:
        g.main()
    output = capsys.readouterr()
    assert error.value.code == 2
    assert "--jobs" in output.err and "1..16" in output.err
    assert "GATE SCOREBOARD" not in output.out
    assert not logs.exists()


@pytest.mark.parametrize("value", ["auto", "AUTO", "Auto"])
def test_jobs_count_accepts_auto_case_insensitively(value):
    g = _load_runner()
    assert g._jobs_count(value) == "auto"


@pytest.mark.parametrize("value", ["0", "17", "x"])
def test_jobs_count_rejects_out_of_range_with_auto_in_the_message(value):
    g = _load_runner()
    with pytest.raises(Exception) as error:
        g._jobs_count(value)
    assert str(error.value) == "--jobs must be an integer in 1..16 or auto"


_GIB = 2 ** 30


@pytest.mark.parametrize("cpus, mem_bytes, expected", [
    (8, 15 * _GIB, 6),
    (8, 10 * _GIB, 6),
    (8, 8 * _GIB, 4),  # leaf-ci-run-1 and run-2: cpus 8, 8 GiB
    (36, 72 * _GIB, 16),
    (4, 7 * _GIB, 2),
    (2, 3 * _GIB, 1),
    (1, None, 1),
    (72, 144 * _GIB, 16),
    (24, 72 * _GIB, 16),
    (36, 9 * _GIB, 4),
    (3, 12 * _GIB, 2),
    (3, 5 * _GIB, 2),
    (5, 15 * _GIB, 3),
    (2.5, 8 * _GIB, 1),
    (3.0, None, 2),
])
def test_resolve_auto_jobs_is_bound_by_cpu_memory_and_the_cap(cpus, mem_bytes, expected):
    g = _load_runner()
    assert g.resolve_auto_jobs(cpus, mem_bytes) == expected


def _fake_cgroup(root, files):
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="ascii")


@pytest.mark.parametrize("files, expected", [
    ({"sys/fs/cgroup/cpu.max": "200000 100000\n"}, 2.0),
    ({"sys/fs/cgroup/cpu.max": "max 100000\n"}, 12.0),
    ({"sys/fs/cgroup/cpu/cpu.cfs_quota_us": "400000\n",
      "sys/fs/cgroup/cpu/cpu.cfs_period_us": "100000\n"}, 4.0),
    ({"sys/fs/cgroup/cpu/cpu.cfs_quota_us": "-1\n",
      "sys/fs/cgroup/cpu/cpu.cfs_period_us": "100000\n"}, 12.0),
    ({"sys/fs/cgroup/cpu.max": "garbage\n"}, 12.0),
    ({}, 12.0),
])
def test_effective_cpus_reads_the_container_quota_not_the_host(
        tmp_path, monkeypatch, files, expected):
    g = _load_runner()
    monkeypatch.setattr(g, "_affinity_cpus", lambda: 12)
    _fake_cgroup(tmp_path, files)
    assert g._effective_cpus(str(tmp_path)) == expected


def test_effective_cpus_quota_never_exceeds_affinity(tmp_path, monkeypatch):
    g = _load_runner()
    monkeypatch.setattr(g, "_affinity_cpus", lambda: 3)
    _fake_cgroup(tmp_path, {"sys/fs/cgroup/cpu.max": "800000 100000\n"})
    assert g._effective_cpus(str(tmp_path)) == 3.0


def test_effective_cpus_unreadable_cgroup_falls_back_without_raising(tmp_path, monkeypatch):
    g = _load_runner()
    monkeypatch.setattr(g, "_affinity_cpus", lambda: 5)
    # A directory where the file should be: open() fails with an OSError.
    (tmp_path / "sys" / "fs" / "cgroup" / "cpu.max").mkdir(parents=True)
    assert g._effective_cpus(str(tmp_path)) == 5.0


@pytest.mark.parametrize("files, expected", [
    ({"sys/fs/cgroup/memory.max": f"{4 * 2 ** 30}\n",
      "proc/meminfo": "MemTotal:       16777216 kB\nMemFree: 1 kB\n"}, 4 * 2 ** 30),
    ({"sys/fs/cgroup/memory.max": "max\n",
      "proc/meminfo": "MemTotal:       16777216 kB\n"}, 16 * 2 ** 30),
    ({"sys/fs/cgroup/memory/memory.limit_in_bytes": f"{2 ** 63 - 4096}\n",
      "proc/meminfo": "MemTotal:       8388608 kB\n"}, 8 * 2 ** 30),
    ({"sys/fs/cgroup/memory/memory.limit_in_bytes": f"{6 * 2 ** 30}\n"}, 6 * 2 ** 30),
    ({}, None),
])
def test_effective_mem_bytes_takes_the_smaller_of_cgroup_and_meminfo(
        tmp_path, files, expected):
    g = _load_runner()
    _fake_cgroup(tmp_path, files)
    assert g._effective_mem_bytes(str(tmp_path)) == expected


@pytest.mark.parametrize("boundary", ["run_suite_guarded", "_run_parallel_suite"])
def test_jobs_worker_exception_becomes_a_fail_row_without_losing_the_scoreboard(
        tmp_path, monkeypatch, capsys, boundary):
    g = _load_runner()
    suites = _jobs_catalog(g, 8)
    monkeypatch.setattr(g, "build_suites", lambda: suites)
    real = getattr(g, boundary)

    def faulty(suite, *args, **kwargs):
        if suite.id == suites[2].id:
            raise RuntimeError("worker drill")
        return real(suite, *args, **kwargs)

    monkeypatch.setattr(g, boundary, faulty)
    rc, output = _jobs_main(g, monkeypatch, capsys, tmp_path,
                            ["--jobs", "4", "--retry", "0"])
    assert rc == 1
    assert "GATE SCOREBOARD" in output
    assert "RuntimeError: worker drill" in output
    assert "suites: 7 PASS  1 FAIL" in output
    rows = [line for line in output.splitlines() if line.startswith("pool suite")]
    assert [line.split("  ")[0] for line in rows] == [s.label for s in suites]


def test_jobs_fail_fast_serial_red_leaves_every_pool_suite_unrun(
        tmp_path, monkeypatch, capsys):
    import json
    g = _load_runner()
    suites = _jobs_catalog(g, 8)
    # Two prelude writers sharing the authored lock: the first red must stop
    # the second writer and every suite after the prelude.
    suites[1].id, suites[3].id = "web-build", "harness-tsc-build"
    suites[1].reset_authored = suites[3].reset_authored = True
    monkeypatch.setattr(g, "build_suites", lambda: suites)
    ran = []
    pools_opened = []
    real_pool = g.ThreadPoolExecutor

    def serial_red(suite, log_dir, retry):
        ran.append(suite.id)
        return g.Result(suite, "FAIL", "err", 0.0, note="serial red"), 1

    class CountedPool(real_pool):
        def __init__(self, *args, **kwargs):
            pools_opened.append(kwargs.get("max_workers"))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(g, "_run_parallel_suite", serial_red)
    monkeypatch.setattr(g, "ThreadPoolExecutor", CountedPool)
    result_file = tmp_path / "result.json"
    rc, output = _jobs_main(g, monkeypatch, capsys, tmp_path, [
        "--jobs", "4", "--retry", "0", "--fail-fast",
        "--result-json", str(result_file),
    ])
    assert rc == 1
    assert ran == [suites[1].id]
    results = json.loads(result_file.read_text(encoding="utf-8"))["results"]
    assert [r["id"] for r in results] == [suites[1].id]
    rest_ids = {s.id for s in suites if s.id not in g._PRELUDE_WRITERS}
    assert len(rest_ids) == 6
    assert not rest_ids.intersection(r["id"] for r in results)
    # Only the prelude opened a pool: a prelude red never starts the rest phase.
    assert len(pools_opened) == 1
    assert "suites: 0 PASS  1 FAIL" in output


def test_jobs_fail_fast_stops_new_suites_and_waits_for_in_flight_children(
        tmp_path, monkeypatch, capsys):
    g = _load_runner()
    suites = _jobs_catalog(g, 8)
    monkeypatch.setattr(g, "build_suites", lambda: suites)
    monkeypatch.setattr(g, "AUTHORED_TOOLS", tmp_path / "authored.json")
    rendezvous = threading.Barrier(4)
    red_worker_finished = threading.Event()
    ran = []
    finished = []
    lock = threading.Lock()
    real_pool = g.ThreadPoolExecutor

    class ObservedPool(real_pool):
        def submit(self, fn, group):
            future = super().submit(fn, group)
            if group[0].id == suites[0].id:
                future.add_done_callback(lambda _: red_worker_finished.set())
            return future

    def controlled_suite(suite, log_dir, attempt):
        with lock:
            ran.append(suite.id)
        rendezvous.wait(timeout=10)
        if suite.id == suites[0].id:
            return g.Result(suite, "FAIL", "err", 0.0, note="deliberate red")
        # Release only after the red pool worker has published red and stopped.
        # No scheduler-sensitive sleep between a failure and a new dispatch.
        assert red_worker_finished.wait(timeout=10)
        with lock:
            finished.append(suite.id)
        return g.Result(suite, "PASS", "2", 0.0)

    monkeypatch.setattr(g, "ThreadPoolExecutor", ObservedPool)
    monkeypatch.setattr(g, "run_suite_guarded", controlled_suite)
    rc, output = _jobs_main(g, monkeypatch, capsys, tmp_path,
                            ["--jobs", "4", "--retry", "0", "--fail-fast"])
    assert rc == 1
    assert len(ran) == 4 and len(finished) == 3
    assert len(set(s.id for s in suites) - set(ran)) == 4
    assert "in-flight suites finished" in output
    assert "suites: 3 PASS  1 FAIL" in output
    rows = [line for line in output.splitlines() if line.startswith("pool suite")]
    assert [line.split("  ")[0] for line in rows] == [s.label for s in suites if s.id in ran]

# Server test files no gate Suite runs, each with the reason it is not registered yet. An entry
# is a known gap, never an exemption: register the file when its reason clears (#213).
UNREGISTERED_SERVER_TESTS = {
    "test_acadrust_adapter.py": "skips 2 when run alone: needs its skip reasons allowlisted",
    "test_active_session_authority.py": "red on main: 1 of 3 fails when run alone",
    "test_arlo_design_adapter.py": "skips 1 when run alone: needs its skip reasons allowlisted",
    "test_campaign_capability_api_postgres.py": "needs an explicit DATABASE_URL: a db_gated row",
    "test_conversation_model.py": "red on main: 1 fails when run alone",
    "test_conversation_poison.py": "skips 4 when run alone: needs its skip reasons allowlisted",
    "test_conversation_recovery.py": "skips 5 when run alone: needs its skip reasons allowlisted",
    "test_conversation_retention.py": "skips 1 when run alone: needs its skip reasons allowlisted",
    "test_conversation_write.py": "skips 6 when run alone: needs its skip reasons allowlisted",
    "test_count_by_layer_lsp_json.py": "skips 1 when run alone: needs its skip reasons allowlisted",
    "test_customization_postgres_integration.py": "imports scripts.* as a package: needs a repo-root row that avoids the platform/ shadowing",
    "test_demand.py": "skips 1 when run alone: needs its skip reasons allowlisted",
    "test_project_repository_edit_coordination.py": "imports leaf_platform: needs a repo-root row",
    "test_published_source_containment.py": "skips 1 when run alone: needs its skip reasons allowlisted",
    "test_request_journal_activation_postgres.py": "skips 11 when run alone: needs its skip reasons allowlisted",
    "test_rewind.py": "red on main: 5 of 12 fail when run alone",
    "test_solar_cad_template_manifest.py": "imports server.* as a package: needs a repo-root row",
    "test_template_store.py": "red on main: 3 fail when run alone",
    "test_uploaded_live_read_production_contract.py": "red on main: 2 of 19 fail when run alone",
}


_PYTEST_PATH_OPTIONS = frozenset({"--ignore", "--ignore-glob", "--deselect"})


def _server_test_targets(suites, tests_dir):
    """Server test files the suites actually run.

    A target is a plain argument, never an option such as --ignore=... nor the
    value that follows a path option, resolved against the suite's own cwd and
    landing directly in tests_dir. A file named only in an exclusion, or a
    same-named file under another directory, is not coverage.
    """
    tests_dir = Path(tests_dir).resolve()
    targets = set()
    for suite in suites:
        skip_next = False
        for arg in suite.argv:
            text = str(arg)
            if skip_next:
                skip_next = False
                continue
            if text.startswith("-"):
                skip_next = text in _PYTEST_PATH_OPTIONS
                continue
            path = Path(text)
            if not path.is_absolute():
                path = Path(suite.cwd) / path
            path = path.resolve()
            if path.parent == tests_dir and re.fullmatch(r"test_[A-Za-z0-9_]+\.py", path.name):
                targets.add(path.name)
    return targets


def test_server_test_targets_count_only_real_targets(tmp_path):
    server = tmp_path / "server"
    tests = server / "tests"
    tests.mkdir(parents=True)
    other = tmp_path / "harness"
    other.mkdir()
    suites = [
        SimpleNamespace(cwd=server, argv=["python", "-m", "pytest", "tests/test_a.py",
                                          "--ignore=tests/test_b.py"]),
        SimpleNamespace(cwd=server, argv=["python", "-m", "pytest", "--ignore", "tests/test_c.py",
                                          "--deselect", "tests/test_d.py"]),
        SimpleNamespace(cwd=other, argv=["python", "-m", "pytest", "tests/test_e.py"]),
        SimpleNamespace(cwd=server, argv=["python", "-m", "pytest", "tests/test_f.py::test_one"]),
    ]
    assert _server_test_targets(suites, tests) == {"test_a.py"}


def test_x07_role_product_wrapper_registered_with_thirteen_cases():
    g = _load_runner()
    suite = next(suite for suite in g.build_suites() if suite.id == 'server-x07-offline')
    target = (Path('..') / 'tools' / 'xbench' / 'tests' / 'test_x07_role_product_journeys.py').as_posix()
    assert suite.argv.count(target) == 1
    assert suite.expected >= 432
    assert suite.allowed_skip_reasons == (
        r'X07 actual JSX dependency set unavailable on this host; Node-prepared replay required',)


def test_string_tag_suites_registered():
    runner = _load_runner()
    suites = runner.build_suites()
    for sid, target, floor, database in (
        ("server-solar-string-tags", "tests/test_solar_string_tags.py", 82, False),
        ("server-project-string-tags", "tests/test_project_string_tags.py", 48, True),
    ):
        rows = [suite for suite in suites if suite.id == sid]
        assert len(rows) == 1
        suite = rows[0]
        assert suite.kind == "pytest" and suite.cwd == runner.SERVER
        assert suite.expected == floor
        assert suite.uses_database is database and suite.db_gated is database
        assert not suite.opt_in_env and not suite.db_deferred
        assert suite.allowed_skip_reasons == () and suite.database_skip_reasons == ()
        if database:
            assert suite.argv == runner._unprivileged_pytest(target)
            launched = runner._py_pytest(target)[2:]
            assert _unprivileged_helper().validate_args(launched) == launched
        else:
            assert suite.argv == runner._py_pytest(target)
    registered = _server_test_targets(suites, runner.SERVER / "tests")
    assert {"test_solar_string_tags.py", "test_project_string_tags.py"} <= registered


def test_every_server_test_file_is_registered_or_named():
    g = _load_runner()
    registered = _server_test_targets(g.build_suites(), REPO / "server" / "tests")
    files = {p.name for p in (REPO / "server" / "tests").glob("test_*.py")}
    named = set(UNREGISTERED_SERVER_TESTS)
    assert not files - registered - named, (
        "server test files no Suite runs and no entry names: "
        f"{sorted(files - registered - named)}")
    assert not named & registered, f"registered files still listed as gaps: {sorted(named & registered)}"
    assert not named - files, f"gap entries for files that no longer exist: {sorted(named - files)}"


def test_drawing_bootstrap_scope_callers_is_mandatory_and_hermetic():
    import json

    g = _load_runner()
    rows = [s for s in g.build_suites() if s.id == "server-drawings-bootstrap-scope-callers"]
    assert len(rows) == 1
    suite = rows[0]
    assert suite.kind == "pytest" and suite.cwd == g.SERVER
    assert suite.argv == g._py_pytest("tests/test_drawings_bootstrap_scope_callers.py")
    assert suite.expected == 33
    assert not suite.opt_in_env and not suite.db_gated and not suite.db_deferred
    selection = json.loads((REPO / "scripts/ci/test-selection-map.json").read_text(encoding="utf-8"))
    assert selection["mandatory_suite_ids"].count(suite.id) == 1


def test_web_walk_unit_is_one_mandatory_fixed_script_row():
    import json
    g = _load_runner()
    rows = [s for s in g.build_suites() if s.id == "web-walk-unit"]
    assert len(rows) == 1
    suite = rows[0]
    assert suite.label == "Studio walk unit tests"
    assert suite.kind == "script" and suite.cwd == g.WEB
    assert suite.argv == [g._npm(), "run", "check:walk-unit"]
    assert suite.expected is None
    assert not suite.opt_in_env and not suite.db_gated and not suite.db_deferred
    assert not suite.allowed_skip_reasons and not suite.allowed_vitest_skips
    package = json.loads((g.WEB / "package.json").read_text(encoding="utf-8"))
    assert package["scripts"]["check:walk-unit"].split() == [
        "node", "--test", "walk/featureMap.test.mjs", "walk/pureRegistries.test.mjs",
        "walk/controlInventory.test.mjs", "walk/processTable.test.mjs",
        "walk/stackEnv.test.mjs", "walk/stackPorts.test.mjs", "walk/serverDiagnostics.test.mjs", "walk/memory.test.mjs",
        "walk/buildFlags.test.mjs", "walk/engineArtifacts.test.mjs",
        "walk/testIdentity.test.mjs",
        "walk/stackIdentity.test.mjs",
        "walk/report.test.mjs", "walk/walkSpecs.test.mjs", "e2e/walk/collection.test.mjs", "e2e/walk/probes.test.mjs", "e2e/walk/stateRecipes.test.mjs", "e2e/walk/unsupported.test.mjs", "e2e/walk/lenses.test.mjs",
        "e2e/walk/uxMetrics.test.mjs",
        "e2e/walk/uxEvidence.test.mjs",
        "e2e/walk/uxProbe.test.mjs",
        "e2e/walk/accessibilityMeasurements.test.mjs",
        "e2e/walk/performanceMeasurements.test.mjs",
        "e2e/walk/endUserMeasurements.test.mjs",
        "e2e/walk/opsSreMeasurements.test.mjs",
        "e2e/walk/qcDevMeasurements.test.mjs",
        "e2e/walk/redHatMeasurements.test.mjs",
        "e2e/walk/supportMeasurements.test.mjs",
        "e2e/walk/uiUxMeasurements.test.mjs",
        "e2e/walk/unfamiliarMeasurements.test.mjs",
        "e2e/walk/personaMeasurementBundle.test.mjs",
        "e2e/walk/mobileTouchMeasurements.test.mjs",
    ]
    selection = json.loads((REPO / "scripts/ci/test-selection-map.json").read_text(encoding="utf-8"))
    assert selection["mandatory_suite_ids"].count(suite.id) == 1


def test_studio_walk_regressions_is_one_mandatory_fixed_script_row():
    g = _load_runner()
    suites = g.build_suites()
    rows = [s for s in suites if s.id == "studio-walk-regressions"]
    assert len(rows) == 1
    suite = rows[0]
    assert suite.kind == "script" and suite.cwd == g.REPO
    assert suite.argv == ["node", "web/e2e/regressions/runGate.mjs"]
    assert suite.expected is None and 660 < suite.timeout_s <= 900
    assert not suite.opt_in_env and not suite.db_gated and not suite.db_deferred
    assert not suite.allowed_skip_reasons and not suite.allowed_vitest_skips
    selftest = next(s for s in suites if s.id == "gate-runner-selftest")
    assert "test_studio_walk_regression_gate.py" in selftest.argv
    config = (REPO / "web/playwright.regressions.config.mjs").read_text(encoding="utf-8")
    assert "'**/*.spec.mjs'" in config
    fixtures = list((REPO / "web/e2e/regressions/gate-fixtures").glob("*.case.mjs"))
    assert {p.name for p in fixtures} == {f"{name}.case.mjs" for name in ("pass", "failure", "skip", "empty")}
    assert all(not p.match("*.spec.mjs") for p in fixtures)


@pytest.mark.parametrize("code", [1, 3, 4, 75, 76, 124, 127])
def test_studio_walk_nonzero_verdicts_fail_through_run_suite(code, tmp_path, monkeypatch):
    g = _load_runner()
    suite = next(s for s in g.build_suites() if s.id == "studio-walk-regressions")
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    if code == 75:
        clock = {"now": 1000.0}
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            clock["now"] += seconds

        monkeypatch.setattr(g.time, "sleep", sleep)
        monkeypatch.setattr(g.time, "perf_counter", lambda: clock["now"])
    monkeypatch.setattr(g.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=code, stdout=f"regression rejected: {code}\n", stderr=""))
    result = g.run_suite(suite, tmp_path, reporting_disabled=True)
    assert result.status == "FAIL"
    if code == 75:
        assert result.queued_exhausted is True
        assert result.note.startswith("queued:")
        assert result.note.endswith("over 600.0 s")


@pytest.mark.parametrize("fault", ["spawn", "timeout"])
def test_studio_walk_process_errors_fail_through_run_suite(fault, tmp_path, monkeypatch):
    g = _load_runner()
    suite = next(s for s in g.build_suites() if s.id == "studio-walk-regressions")
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)

    def broken_child(*args, **kwargs):
        if fault == "spawn":
            raise OSError("W3e child unavailable")
        raise subprocess.TimeoutExpired(suite.argv, suite.timeout_s)

    monkeypatch.setattr(g.subprocess, "run", broken_child)
    result = g.run_suite(suite, tmp_path, reporting_disabled=True)
    assert result.status == "FAIL"
    assert ("spawn failure" if fault == "spawn" else "TIMEOUT") in result.note


def test_sip_r3c_multi_add_gate_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    for suite_id, directory, floor, database in (
            ("server-sip-r3c-multi-add", "server", 12, False),
            ("platform-sip-r3c-multi-add", "platform", 6, True)):
        suite = suites[suite_id]
        assert suite.id == suite_id
        assert suite.cwd == REPO / directory
        assert suite.argv == runner._py_pytest("tests/test_sip_r3c_multi_add.py")
        assert suite.kind == "pytest" and suite.expected == floor
        assert suite.uses_database is database and suite.db_gated is database
        assert suite.allowed_skip_reasons == ()
        assert suite.database_skip_reasons == (
            (r"PostgreSQL integration test requires DATABASE_URL",) if database else ())
        assert selection["mandatory_suite_ids"].count(suite_id) == 1
    assert selection["selection_enabled"] is False and selection["phase"] == "shadow"


def test_sip_r3d_conductors_gate_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    for suite_id, directory, floor, database in (
            ("server-sip-r3d-conductors", "server", 12, False),
            ("platform-sip-r3d-conductors", "platform", 6, True)):
        suite = suites[suite_id]
        assert suite.id == suite_id
        assert suite.cwd == REPO / directory
        assert suite.argv == runner._py_pytest("tests/test_sip_r3d_conductors.py")
        assert suite.kind == "pytest" and suite.expected == floor
        assert suite.uses_database is database and suite.db_gated is database
        assert suite.allowed_skip_reasons == ()
        assert suite.database_skip_reasons == (
            (r"PostgreSQL integration test requires DATABASE_URL",) if database else ())
        assert selection["mandatory_suite_ids"].count(suite_id) == 1
    assert selection["selection_enabled"] is False and selection["phase"] == "shadow"


def test_R14C_32_mandatory_registration():
    """R14C-32 Exact mandatory IDs, paths, measured floors, placement and no skips."""
    runner = _load_runner()
    rows = runner.build_suites()
    ids = [suite.id for suite in rows]
    suites = {suite.id: suite for suite in rows}
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    wanted = ["server-sip-r14-" + name for name in ("admission", "worker", "proof")]
    for name, floor in zip(wanted, (8, 34, 36)):
        suite = suites[name]
        assert ids.count(name) == selection["mandatory_suite_ids"].count(name) == 1
        assert suite.cwd == REPO / "server"
        assert suite.argv == runner._py_pytest("tests/test_sip_r14_" + name.rsplit("-", 1)[1] + ".py")
        assert suite.kind == "pytest" and suite.expected == floor
        assert not suite.db_gated and not suite.uses_database
        assert suite.allowed_skip_reasons == suite.database_skip_reasons == ()
    for ordered in (ids, selection["mandatory_suite_ids"]):
        start = ordered.index("server-sip-r14-evidence") + 1
        assert ordered[start:start + 3] == wanted
    mandatory = selection["mandatory_suite_ids"]
    assert mandatory.count("platform-sip-r14-exchange") == 1
    start = mandatory.index("platform-sip-r14-exchange")
    assert mandatory[start:start + 2] == ["platform-sip-r14-exchange", "platform-sip-r14-sizing"]
    assert suites["gate-runner-selftest"].expected == 272  # SEL-303b mirror registration.


def test_sip_r14_exchange_gate_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    selection = json.loads(
        (SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    suite = suites["platform-sip-r14-exchange"]
    assert suite.cwd == REPO / "platform"
    assert suite.argv == runner._py_pytest("tests/test_sip_r14_exchange.py")
    assert suite.kind == "pytest" and suite.expected == 31
    assert suite.uses_database is True and suite.db_gated is True
    assert suite.allowed_skip_reasons == ()
    assert suite.database_skip_reasons == (
        r"PostgreSQL integration test requires DATABASE_URL",)
    assert selection["mandatory_suite_ids"].count(suite.id) == 1
    mandatory = selection["mandatory_suite_ids"]
    start = mandatory.index(suite.id)
    assert mandatory[start:start + 2] == [suite.id, "platform-sip-r14-sizing"]
    assert selection["selection_enabled"] is False
    assert selection["phase"] == "shadow"


def test_sip_r3e_creation_gate_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    suite = suites["server-solar-tool-panel-groups"]
    # 79 -> 88 for sip-r3e-1: the nine test_group_creation_* rows, measured by the planner.
    # 88 -> 89 for its correction: test_group_creation_duplicate_not_masked.
    assert suite.id == "server-solar-tool-panel-groups"
    assert suite.cwd == REPO / "server"
    assert suite.argv == runner._py_pytest("tests/test_solar_tool_solar_panel_groups.py")
    assert suite.kind == "pytest" and suite.expected == 89
    assert suite.allowed_skip_reasons == ()


def test_pp1_project_proof_identity_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    suite = suites["server-project-proof-identity"]
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    assert suite.cwd == REPO / "server"
    assert suite.argv == runner._py_pytest("tests/test_project_proof_identity.py")
    assert suite.kind == "pytest" and suite.expected == 69
    assert suite.uses_database is True and suite.db_gated is False
    assert suite.allowed_skip_reasons == ()
    assert suite.database_skip_reasons == (r"PostgreSQL integration test requires DATABASE_URL",)
    assert selection["mandatory_suite_ids"].count(suite.id) == 1
    assert selection["selection_enabled"] is False and selection["phase"] == "shadow"


def test_sip_r3e_gate_registration():
    """R3e-2-19 Exact registrations, measured floors and mandatory order."""
    runner = _load_runner()
    rows = runner.build_suites()
    ids = [suite.id for suite in rows]
    suites = {suite.id: suite for suite in rows}
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    for suite_id, directory, floor, database in (
            ("server-sip-r3e-groups", "server", 12, False),
            ("platform-sip-r3e-groups", "platform", 6, True)):
        suite = suites[suite_id]
        assert ids.count(suite_id) == 1
        assert suite.cwd == REPO / directory
        assert suite.argv == runner._py_pytest("tests/test_sip_r3e_groups.py")
        assert suite.kind == "pytest" and suite.expected == floor
        assert suite.uses_database is database and suite.db_gated is database
        assert suite.allowed_skip_reasons == ()
        assert suite.database_skip_reasons == (
            (r"PostgreSQL integration test requires DATABASE_URL",) if database else ())
        assert selection["mandatory_suite_ids"].count(suite_id) == 1
        # Neither row may be switched off: no opt-in flag, no deferred database proof.
        assert suite.opt_in_env == "" and suite.db_deferred == ""
    # Every field of both rows, so a disabled, retimed or relabelled row cannot pass.
    assert suites["server-sip-r3e-groups"] == runner.Suite(
        "server-sip-r3e-groups", "server canonical Solar grouping", "pytest",
        REPO / "server", runner._py_pytest("tests/test_sip_r3e_groups.py"), 12)
    assert suites["platform-sip-r3e-groups"] == runner.Suite(
        "platform-sip-r3e-groups", "platform canonical Solar grouping", "pytest",
        REPO / "platform", runner._py_pytest("tests/test_sip_r3e_groups.py"), 6,
        uses_database=True, db_gated=True,
        database_skip_reasons=(r"PostgreSQL integration test requires DATABASE_URL",))
    # The runner's own order: the server row directly before the platform row, at their frozen place.
    start = ids.index("server-sip-r3e-groups")
    assert ids[start - 1:start + 3] == [
        "server-sip-r3d-conductors", "server-sip-r3e-groups",
        "platform-sip-r3e-groups", "server-sip-r14-evidence"]
    start = selection["mandatory_suite_ids"].index("server-sip-r3e-groups")
    assert selection["mandatory_suite_ids"][start:start + 3] == [
        "server-sip-r3e-groups", "platform-sip-r3e-groups", "platform-sip-r14-exchange"]
    for ordered in (ids, selection["mandatory_suite_ids"]):
        start = ordered.index("server-sip-r14-evidence")
        assert ordered[start:start + 4] == [
            "server-sip-r14-" + name for name in ("evidence", "admission", "worker", "proof")]
    assert selection["selection_enabled"] is False and selection["phase"] == "shadow"
    # B1 transfers 647 cases from the previous 1205 platform floor to their owners.
    assert suites["platform"].expected == 558
    assert suites["gate-runner-selftest"].expected == 272  # SEL-303b mirror registration.


def test_demo_actor_gate_registration():
    runner = _load_runner()
    catalog = runner.build_suites()
    suites = {suite.id: suite for suite in catalog}
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    for suffix, floor, database in (("", 43, False), ("-postgres", 31, True)):
        suite_id = "server-demo-actor" + suffix
        suite = suites[suite_id]
        assert suite.cwd == REPO / "server"
        target = "tests/test_demo_actor" + ("_postgres" if database else "") + ".py"
        assert suite.argv == runner._py_pytest(target)
        assert suite.kind == "pytest" and suite.expected == floor
        assert suite.db_gated is database and suite.uses_database is database
        assert suite.allowed_skip_reasons == ()
        assert suite.database_skip_reasons == (
            (r"PostgreSQL race test requires explicit DATABASE_URL",) if database else ())
        assert suite.opt_in_env == suite.db_deferred == ""
        assert selection["mandatory_suite_ids"].count(suite_id) == 1
    for ordered in ([suite.id for suite in catalog], selection["mandatory_suite_ids"]):
        start = ordered.index("server-demo-provisioning-postgres")
        assert ordered[start:start + 3] == ["server-demo-provisioning-postgres",
                                           "server-demo-actor", "server-demo-actor-postgres"]
    rules = selection["force_full_rules"]
    assert "server/demo_actor.py" in rules
    assert "server/tests/test_demo_actor*.py" in rules


def test_sip_r14_sizing_gate_registration():
    """R14-E Exact row, database classification, floor and relative mandatory order."""
    runner = _load_runner()
    rows = runner.build_suites()
    ids = [suite.id for suite in rows]
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    suite = next(suite for suite in rows if suite.id == "platform-sip-r14-sizing")
    assert suite.id == "platform-sip-r14-sizing"
    assert suite.label == "platform canonical Solar sizing chain"
    assert suite.cwd == REPO / "platform"
    assert suite.argv == runner._py_pytest("tests/test_sip_r14_sizing.py")
    assert suite.kind == "pytest" and suite.expected == 10
    assert suite.uses_database is True and suite.db_gated is True
    assert suite.allowed_skip_reasons == ()
    assert suite.database_skip_reasons == (
        r"PostgreSQL integration test requires DATABASE_URL",)
    assert suite.opt_in_env == "" and suite.db_deferred == ""
    # Dataclass equality also pins defaults (timeouts, aliases and every skip field).
    assert suite == runner.Suite(
        "platform-sip-r14-sizing", "platform canonical Solar sizing chain", "pytest",
        REPO / "platform", runner._py_pytest("tests/test_sip_r14_sizing.py"), 10,
        uses_database=True, db_gated=True,
        database_skip_reasons=(r"PostgreSQL integration test requires DATABASE_URL",))
    for ordered in (ids, selection["mandatory_suite_ids"]):
        assert ordered.count(suite.id) == ordered.count("platform-sip-r14-exchange") == 1
        start = ordered.index("platform-sip-r14-exchange")
        assert ordered[start:start + 2] == ["platform-sip-r14-exchange", suite.id]
    # Other mandatory suites may follow this group; its own adjacency is pinned above.
    assert selection["selection_enabled"] is False and selection["phase"] == "shadow"


def test_sip_w1c_exchange_gate_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    selection = json.loads(
        (SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    suite = suites["platform-sip-w1c-exchange"]
    assert suite == runner.Suite(
        "platform-sip-w1c-exchange", "platform Solar solve proposal exchange custody",
        "pytest", REPO / "platform", runner._py_pytest("tests/test_sip_w1c_exchange.py"), 26,
        uses_database=True, db_gated=True,
        database_skip_reasons=(r"PostgreSQL integration test requires DATABASE_URL",))
    assert selection["mandatory_suite_ids"].count(suite.id) == 1
    mandatory = selection["mandatory_suite_ids"]
    assert mandatory[mandatory.index("platform-sip-r14-sizing") + 1] == suite.id
    assert selection["selection_enabled"] is False and selection["phase"] == "shadow"


def test_w1c_solve_proposal_gate_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    for suffix, floor, database in (("", 31, False), ("-postgres", 8, True)):
        suite = suites["server-w1c-solve-proposal" + suffix]
        assert suite.cwd == REPO / "server"
        assert suite.argv == runner._py_pytest(
            "tests/test_w1c_solve_proposal" + suffix.replace("-", "_") + ".py")
        assert suite.expected == floor
        assert suite.uses_database is database and suite.db_gated is database
        assert selection["mandatory_suite_ids"].count(suite.id) == 1


def test_w1c_commit_solve_gate_registration():
    runner = _load_runner()
    suites = {suite.id: suite for suite in runner.build_suites()}
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    for suffix, floor, database in (("", 42, False), ("-postgres", 6, True)):
        suite_id = "server-w1c-commit-solve" + suffix
        suite = suites[suite_id]
        assert suite == runner.Suite(
            suite_id, "server canonical Solar commit " + ("PostgreSQL" if database else "solve"),
            "pytest", REPO / "server", runner._py_pytest(
                "tests/test_w1c_commit_solve" + suffix.replace("-", "_") + ".py"), floor,
            uses_database=database, db_gated=database,
            database_skip_reasons=((r"PostgreSQL integration test requires DATABASE_URL",) if database else ()))
        assert selection["mandatory_suite_ids"].count(suite_id) == 1
    assert suites["gate-runner-selftest"].expected == 272


def test_lab_git_mirror_gate_registration():
    runner = _load_runner()
    suite = next(s for s in runner.build_suites() if s.id == "server-lab-artifacts-git")
    assert suite == runner.Suite(
        "server-lab-artifacts-git", "server Lab git mirror and stage policy", "pytest",
        REPO / "server", runner._py_pytest("tests/test_lab_artifacts_git.py") +
        ["tests/test_lab_stage_policy.py"], 24,
        uses_database=True, database_skip_reasons=(r"platform DB unreachable: .+",))
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    assert selection["mandatory_suite_ids"].count(suite.id) == 1



class TestProjectDispatch:
    """PP-3A2 F: 25 source-contract rows; Linux CI needs no PowerShell or stack."""

    RUNNER = REPO / "web/scripts/run_unified_local_proof.ps1"
    START = "# >>> project dispatch (PP-3A2 F)"
    END = "# <<< project dispatch"

    def _source(self):
        # Preserve line endings so the legacy hash also catches a CRLF rewrite.
        with self.RUNNER.open(encoding="utf-8", newline="") as stream:
            return stream.read()

    def _parts(self):
        text = self._source()
        assert text.count(self.START) == text.count(self.END) == 1
        prefix, rest = text.split(self.START + "\n")
        block, suffix = rest.split(self.END + "\n")
        return prefix, block, suffix

    @staticmethod
    def _code(text):
        # Match the runner-source idiom in test_proof_string_sizer.py.
        return re.sub(r"#[^\n]*", "", re.sub(r"<#.*?#>", "", text, flags=re.S))

    @staticmethod
    def _catalog():
        source = (SCRIPTS / "run-all-gates.py").read_text(encoding="utf-8")
        match = re.search(r"(?ms)^def build_suites\(.*?(?=^def |\Z)", source)
        assert match is not None
        return re.sub(r"(?m)^\s*#.*$", "", match.group())

    def test_project_mode_admitted(self):
        text = self._code(self._source())
        match = re.search(r"\[ValidateSet\(([^)]*)\)\]\s*\[string\]\$Mode\s*=\s*'account'", text)
        assert match is not None
        assert re.findall(r"'([^']+)'", match[1]) == ["account", "guest", "project"]

    def test_synthetic_mutual_exclusion(self):
        prefix, _, _ = self._parts()
        assert re.search(
            r"if\s*\(\$SyntheticStringSizing\s+-and\s+\$SyntheticRooftop\)\s*\{\s*"
            r"throw 'SyntheticRooftop and SyntheticStringSizing are mutually exclusive'\s*\}",
            self._code(prefix))

    def test_project_string_sizing_refused(self):
        prefix, _, _ = self._parts()
        assert re.search(
            r"if\s*\(\$SyntheticStringSizing\s+-or\s+\$SyntheticRooftop\)\s*\{\s*"
            r"if\s*\(\$Mode -ne 'account'\)\s*\{\s*"
            r"throw 'Synthetic string sizing runs in account mode only'\s*\}",
            self._code(prefix))

    def test_project_rooftop_refused(self):
        prefix, _, _ = self._parts()
        assert re.search(
            r"if\s*\(\$SyntheticStringSizing\s+-or\s+\$SyntheticRooftop\)\s*\{\s*"
            r"if\s*\(\$Mode -ne 'account'\)\s*\{\s*"
            r"throw 'Synthetic string sizing runs in account mode only'\s*\}",
            self._code(prefix))

    def test_early_project_dispatch(self):
        prefix, _, suffix = self._parts()
        legacy = self._code(prefix + suffix)
        for pattern in (r"(?<!function )\bTest-PortOpen\s+\$port", r"\bInvoke-ProofRetentionPrune\b",
                        r"\bNew-Item\b", r"\$env:\w+\s*=", r"\bGet-ProofRuntime\b"):
            match = re.search(pattern, legacy)
            assert match is not None, pattern
            assert match.start() >= len(self._code(prefix)), pattern
        assert "function Test-PortOpen" not in prefix

    def test_project_runtime_requirements(self):
        _, block, _ = self._parts()
        block = self._code(block)
        match = re.search(r"\$ppRequirements\s*=\s*@\((.*?)\n  \)", block, re.S)
        assert match is not None
        assert re.findall(r"\(Join-Path \$repoRoot '([^']+)'\)", match[1]) == [
            r"server\requirements.txt", r"platform\requirements.txt", r"server\requirements-auth.txt"]
        assert re.fullmatch(r"\s*\(Join-Path \$repoRoot '[^']+'\),\s*"
                            r"\(Join-Path \$repoRoot '[^']+'\),\s*"
                            r"\(Join-Path \$repoRoot '[^']+'\)\s*", match[1])
        assert re.findall(r"Get-ProofRuntime[^\n]*", block) == [
            "Get-ProofRuntime -RequirementFiles $ppRequirements"]
        assert "$python = Get-ProofRuntime" in block
        assert not re.search(r"\$ppRequirements\s*\+=", block)

    def test_project_child_environment(self):
        _, block, _ = self._parts()
        assert not re.search(r"\$env:\w+\s*=|SetEnvironmentVariable|\bSet-Location\b|\bNew-Item\b",
                             self._code(block), re.I)

    def test_project_only_overrides(self):
        prefix, block, suffix = self._parts()
        code = self._code(block)
        refusal = ("if ($Mode -ne 'project' -and $ProjectRunRoot) {\n"
                   "  throw 'ProjectRunRoot applies to project mode only'\n}")
        assert code.lstrip().startswith(refusal)
        declaration = "  [string]$ProjectRunRoot = '',\n"
        outside = prefix + suffix
        assert outside.count(declaration) == 1
        assert "  [string]$Mode = 'account',\n" + declaration in prefix
        assert not re.search(r"\$Project\w+", outside.replace(declaration, "", 1), re.I)
        assert "ProjectArtifactRoot" not in code and "ProjectRunId" not in code
        assert code.count("if ($Mode -eq 'project') {") == 1

    def test_supervisor_and_receipt(self):
        _, block, _ = self._parts()
        code = self._code(block)
        call = r"& $python -B (Join-Path $repoRoot 'scripts\proof_project.py') "
        statements = [
            call + "supervise --run-id $ppRun --run-root $ppRunRoot",
            "$ppExit = $LASTEXITCODE",
            call + "verify-receipt --run-id $ppRun --receipt $ppReceipt",
            "$ppReceiptExit = $LASTEXITCODE",
            "if ($ppReceiptExit -ne 0) { throw 'Project proof receipt failed verification' }",
            'Write-Host "Project proof run $ppRun receipt: $ppReceipt"',
            "exit $ppExit",
        ]
        # Adjacent statements forbid success-only verification and an early exit.
        assert re.search(r"\s+".join(map(re.escape, statements)), code)
        assert code.count(call) == 2
        assert "measure-migration" not in code

    def test_legacy_bytes(self):
        import hashlib

        prefix, _, suffix = self._parts()
        legacy = prefix + suffix
        line = "  [string]$ProjectRunRoot = '',\n"
        assert legacy.count(line) == 1
        legacy = legacy.replace(line, "", 1)
        validation = "[ValidateSet('account', 'guest', 'project')]"
        assert legacy.count(validation) == 1
        legacy = legacy.replace(validation, "[ValidateSet('account', 'guest')]", 1)
        # git cat-file -p HEAD:web/scripts/run_unified_local_proof.ps1 at 0981c59c.
        assert hashlib.sha256(legacy.encode("utf-8")).hexdigest() == (
            "fd002fded0a25f78aaff528a2db68aa269d910d1789f6cf144527063667df458")

    def test_gate_registration(self):
        catalog_ids = re.findall(r'\bSuite\(\s*"([^"]+)"', self._catalog())
        selection = (SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8")
        mandatory = re.search(r'"mandatory_suite_ids"\s*:\s*\[([^\]]*)\]', selection, re.S)
        assert mandatory is not None
        mandatory_ids = re.findall(r'"([^"]+)"', mandatory[1])
        for ids in (catalog_ids, mandatory_ids):
            assert ids.count("scripts-proof-project-pg") == 1
            assert ids.count("scripts-proof-project") == 1
            assert ids.index("scripts-proof-project") == ids.index("scripts-proof-project-pg") + 1
            assert [name for name in ids if name.startswith("scripts-proof-project-")] == [
                "scripts-proof-project-pg", "scripts-proof-project-sizing"]

    def test_fake_only_gate_policy(self):
        catalog = self._catalog()
        suite = re.search(r'\bSuite\("gate-runner-selftest",.*?(?=\n\s*Suite\(|\Z)', catalog, re.S)
        assert suite is not None
        selection = (SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8")
        mandatory = re.search(r'"mandatory_suite_ids"\s*:\s*\[([^\]]*)\]', selection, re.S)
        assert mandatory is not None
        assert re.findall(r'"([^"]+)"', mandatory[1]).count("gate-runner-selftest") == 1
        assert '_py_pytest("test_gate_runner.py")' in suite[0]
        source = (SCRIPTS / "run-all-gates.py").read_text(encoding="utf-8")
        defaults = re.search(r"(?ms)^class Suite:.*?(?=^@dataclass)", source)
        assert defaults is not None
        for name, value in (("db_gated", "False"), ("uses_database", "False"),
                            ("opt_in_env", '""'), ("allowed_skip_reasons", "()"),
                            ("database_skip_reasons", "()")):
            assert re.search(rf"(?m)^    {name}:.*?=\s*{re.escape(value)}\s*(?:#.*)?$", defaults[0])
            override = re.search(rf"\b{name}\s*=\s*([^\n]+)", suite[0])
            if override is not None:
                assert re.match(re.escape(value) + r"\s*(?:,|\))", override[1]), name

    def test_project_test_grep_refused(self):
        _, block, _ = self._parts()
        assert "if ($TestGrep) { throw 'TestGrep does not apply to project mode' }" in self._code(block)

    def test_project_keep_run_root_refused(self):
        _, block, _ = self._parts()
        assert "if ($KeepRunRoot) { throw 'KeepRunRoot does not apply to project mode' }" in self._code(block)

    def test_project_nondefault_ports_refused(self):
        _, block, _ = self._parts()
        assert re.search(
            re.escape("if ($WebPort -ne 5275 -or $AppPort -ne 8230 -or $BrokerPort -ne 8240 -or $HarnessPort -ne 8250)")
            + r"\s*\{\s*throw 'Project mode requires the default ports'\s*\}", self._code(block))

    def test_project_relative_root_refused(self):
        _, block, _ = self._parts()
        # IsPathRooted alone accepts drive-relative C:foo and root-relative \foo.
        condition = r"if ($ProjectRunRoot -and (-not [System.IO.Path]::IsPathRooted($ProjectRunRoot) -or $ProjectRunRoot -notmatch '^(?:[a-zA-Z]:[\\/]|[\\/]{2}[^\\/]+[\\/][^\\/]+(?:[\\/]|$))'))"
        assert re.search(re.escape(condition) + r"\s*\{\s*throw 'ProjectRunRoot must be an absolute path'\s*\}", self._code(block))

    def test_project_root_trailing_separator(self):
        _, block, _ = self._parts()
        code = self._code(block)
        normalized = r"$ppRunRoot = if ($ProjectRunRoot) { $ProjectRunRoot.TrimEnd([char[]]'\/') } else {"
        receipt = "$ppReceipt = Join-Path (Join-Path $ppRunRoot 'artifacts') 'project-proof-receipt.json'"
        supervisor = "supervise --run-id $ppRun --run-root $ppRunRoot"
        verifier = "verify-receipt --run-id $ppRun --receipt $ppReceipt"
        assert code.count(normalized) == 1
        assert code.index("throw 'ProjectRunRoot must be an absolute path'") < code.index(normalized)
        assert code.index(normalized) < code.index(receipt) < code.index(supervisor) < code.index(verifier)
        assert len(re.findall(r"(?m)^\s*\$ppRunRoot\s*=", code)) == 1
        assert len(re.findall(r"(?m)^\s*\$ppReceipt\s*=", code)) == 1

    def test_project_drive_root_refused(self):
        _, block, _ = self._parts()
        code = self._code(block)
        # GetPathRoot also covers UNC share roots; both slash styles are trimmed.
        refusal = r"""  if ($ppRunRoot.Replace('/', '\') -eq [System.IO.Path]::GetPathRoot($ppRunRoot).TrimEnd([char[]]'\/')) {
    throw 'ProjectRunRoot must not be a filesystem root'
  }
"""
        assert code.count(refusal) == 1
        assert code.index("$ppRunRoot =") < code.index(refusal) < code.index("$ppReceipt =")
        assert code.index(refusal) < code.index("Get-ProofRuntime")

    def test_project_refusals_before_side_effects(self):
        prefix, block, _ = self._parts()
        code = self._code(block)
        # Pin the entire refusal prefix: inserted calls, environment writes, allocation,
        # nested conditions or a guard moved below bootstrap cannot hide between checks.
        refusals = r"""if ($Mode -ne 'project' -and $ProjectRunRoot) {
  throw 'ProjectRunRoot applies to project mode only'
}
if ($Mode -eq 'project') {
  if ($TestGrep) { throw 'TestGrep does not apply to project mode' }
  if ($KeepRunRoot) { throw 'KeepRunRoot does not apply to project mode' }
  if ($WebPort -ne 5275 -or $AppPort -ne 8230 -or $BrokerPort -ne 8240 -or $HarnessPort -ne 8250) {
    throw 'Project mode requires the default ports'
  }
  if ($ProjectRunRoot -and (-not [System.IO.Path]::IsPathRooted($ProjectRunRoot) -or $ProjectRunRoot -notmatch '^(?:[a-zA-Z]:[\\/]|[\\/]{2}[^\\/]+[\\/][^\\/]+(?:[\\/]|$))')) {
    throw 'ProjectRunRoot must be an absolute path'
  }
"""
        assert code.startswith(refusals)
        assert code.index('Get-ProofRuntime') > len(refusals)
        assert not re.search(r"\b(?:Test-PortOpen|Invoke-ProofRetentionPrune|New-Item|Get-ProofRuntime)\b|\$env:\w+\s*=", self._code(prefix))

    def test_project_run_identity_and_root(self):
        _, block, _ = self._parts()
        code = self._code(block)
        assert code.count("$ppRun = 'pp3-' + [guid]::NewGuid().ToString('N')") == 1
        assert re.findall(r"(?m)^\s*\$ppRun\s*=.*", code) == [
            "  $ppRun = 'pp3-' + [guid]::NewGuid().ToString('N')"]
        assert re.search(re.escape(r"$ppRunRoot = if ($ProjectRunRoot) { $ProjectRunRoot.TrimEnd([char[]]'\/') } else {")
                         + r"\s*" + re.escape('Join-Path ([System.IO.Path]::GetTempPath()) "leaf-unified-project-e2e-$ppRun"')
                         + r"\s*\}", code)
        assert len(re.findall(r"(?m)^\s*\$ppRunRoot\s*=", code)) == 1

    def test_project_supervise_exact_argv(self):
        _, block, _ = self._parts()
        code = self._code(block)
        assert re.findall(r"(?m)^\s*&[^\n]+\bsupervise\b[^\n]*", code) == [
            r"  & $python -B (Join-Path $repoRoot 'scripts\proof_project.py') supervise --run-id $ppRun --run-root $ppRunRoot"]
        assert not re.search(r"--(?:artifact-root|\w+-port|keep-run-root)|@ppKeepArgs", code)

    def test_project_receipt_exact_path(self):
        _, block, _ = self._parts()
        code = self._code(block)
        assert re.findall(r"(?m)^\s*\$ppReceipt\s*=[^\n]+", code) == [
            "  $ppReceipt = Join-Path (Join-Path $ppRunRoot 'artifacts') 'project-proof-receipt.json'"]
        assert re.findall(r"(?m)^\s*&[^\n]+\bverify-receipt\b[^\n]*", code) == [
            r"  & $python -B (Join-Path $repoRoot 'scripts\proof_project.py') verify-receipt --run-id $ppRun --receipt $ppReceipt"]

    def test_project_receipt_failure_throws(self):
        _, block, _ = self._parts()
        assert re.search(re.escape("$ppReceiptExit = $LASTEXITCODE") + r"\s+"
                         + re.escape("if ($ppReceiptExit -ne 0) { throw 'Project proof receipt failed verification' }"), self._code(block))

    def test_project_supervisor_exit_preserved(self):
        _, block, _ = self._parts()
        code = self._code(block)
        assert re.search(r"supervise --run-id \$ppRun --run-root \$ppRunRoot\s+"
                         + re.escape("$ppExit = $LASTEXITCODE"), code)
        assert re.findall(r"(?m)^\s*\$ppExit\s*=[^\n]+", code) == ["  $ppExit = $LASTEXITCODE"]
        assert re.findall(r"(?m)^\s*exit\s+[^\n]+", code) == ["  exit $ppExit"]
        assert code.rstrip().endswith("exit $ppExit\n}")

    def test_project_summary_names_run_and_receipt(self):
        _, block, _ = self._parts()
        assert re.findall(r"(?m)^\s*Write-Host[^\n]+", self._code(block)) == [
            '  Write-Host "Project proof run $ppRun receipt: $ppReceipt"']


def test_pp3b_gate_registration():
    runner = _load_runner()
    suites = [s for s in runner.build_suites() if s.id == "web-project-proof-contract"]
    assert len(suites) == 1
    suite = suites[0]
    assert suite.cwd == runner.WEB and suite.kind == "script" and suite.expected is None
    assert suite.argv == ["node", "--input-type=module", "-e", "import { startVitest } from 'vitest/node'; const ctx = await startVitest('test', ['e2e/project/projectProof.test.mjs'], { config: false, run: true, environment: 'node', include: ['e2e/project/projectProof.test.mjs'], exclude: ['node_modules/**'], reporters: ['verbose'] }); if (!ctx) process.exitCode = 1; else { const rows = ctx.state.getFiles().flatMap(file => file.tasks); if (rows.length !== 28 || rows.some(row => row.type !== 'test' || row.result?.state !== 'pass')) process.exitCode = 1; await ctx.close(); }"]
    assert not suite.db_gated and not suite.uses_database and not suite.opt_in_env
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    assert selection["mandatory_suite_ids"].count(suite.id) == 1
    source = (runner.WEB / "e2e/project/projectProof.test.mjs").read_text(encoding="utf-8")
    assert len(re.findall(r"^it\('", source, re.MULTILINE)) == 28
    assert runner.serial_suite_reason(suite) == ""
    assert runner.conflict_resources(suite) == frozenset()


def test_r14f1_gate_registration():
    runner = _load_runner()
    catalog = runner.build_suites()
    suites = [suite for suite in catalog if suite.id == "scripts-proof-project-sizing"]
    assert len(suites) == 1
    suite = suites[0]
    assert suite.cwd == SCRIPTS and suite.kind == "pytest" and suite.expected == 62
    assert suite.argv == runner._py_pytest("test_proof_project_sizing.py")
    assert not suite.db_gated and not suite.uses_database and not suite.opt_in_env
    assert suite.allowed_skip_reasons == suite.database_skip_reasons == ()
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    mandatory = selection["mandatory_suite_ids"]
    assert mandatory.count(suite.id) == 1
    assert mandatory.index(suite.id) == mandatory.index("scripts-proof-project") + 1
    ids = [item.id for item in catalog]
    assert ids.index(suite.id) == ids.index("scripts-proof-project") + 1
    assert next(item for item in catalog if item.id == "scripts-proof-project").expected == 376


# Early-feedback scheduler proofs use the actual runner with inert suite
# processes. They prove ordering and reporting, not product correctness.
def test_web_stage_contracts_have_one_early_owner():
    g = _load_runner()
    suites = g.build_suites()
    rows = [s for s in suites if s.id == "web-stage-source-contracts"]
    assert len(rows) == 1
    row = rows[0]
    files = ["src/site/surfaceGates.test.js", "src/site/toolCastStageBar.test.js"]
    assert row.kind == "vitest" and row.cwd == g.WEB and row.expected == 1
    assert row.argv == [g._npm(), "run", "test:unit", "--", *files, "--maxWorkers=1"]
    assert row.id in g._EARLY_FEEDBACK_SUITES
    import json
    selection = json.loads((g.REPO / "scripts/ci/test-selection-map.json").read_text())
    assert selection["mandatory_suite_ids"].count(row.id) == 1
    for shard in range(1, 7):
        heavy = next(s for s in suites if s.id == f"web-vitest-{shard}")
        for file in files:
            assert heavy.argv.count(f"--exclude={file}") == 1
    assert not row.allowed_vitest_skips


def test_early_feedback_collects_all_reds_and_never_starts_heavy(tmp_path, monkeypatch, capsys):
    g = _load_runner()
    suites = [g.Suite(name, name, "script", tmp_path, ["fixture"], None)
              for name in ["web-build", "harness-tsc-noemit", "server-campaign-dxf-inventory", "server-sip-r5-routes",
                           "web-stage-source-contracts", "web-studio-panels-proof"]]
    seen = []
    def run(suite, *_args, **_kwargs):
        seen.append(suite.id)
        return g.Result(suite, "FAIL", "err", 0.01, note="fixture type/contract error")
    monkeypatch.setattr(g, "run_suite_guarded", run)
    monkeypatch.setattr(g, "record_attempt", lambda *_args: None)
    monkeypatch.setattr(g.subprocess, "run", lambda *_args, **_kwargs: pytest.fail("heavy setup started"))
    results, attempts = g.run_suites_parallel(suites, tmp_path, 2, 3, True,
                                             early_feedback=True,
                                             before_heavy_command=["trusted-ci", "--heavy-prerequisites"])
    assert set(seen) == {"harness-tsc-noemit", "server-campaign-dxf-inventory", "server-sip-r5-routes", "web-stage-source-contracts"}
    assert len(seen) == 4 and all(n == 1 for n in attempts.values())
    assert all(r.status == "FAIL" for r in results)
    output = capsys.readouterr().out
    assert "GATE_RESULT id=harness-tsc-noemit status=FAIL" in output
    assert "GATE_RESULT id=server-campaign-dxf-inventory status=FAIL" in output
    assert "GATE_RESULT id=web-stage-source-contracts status=FAIL" in output
    assert "GATE_RESULT id=server-sip-r5-routes status=FAIL" in output
    assert "heavy_started=0" in output


def test_early_feedback_healthy_catalog_parity_and_dependency_barrier(tmp_path, monkeypatch):
    g = _load_runner()
    names = ["web-studio-panels-proof", "harness-tsc-noemit", "web-build",
             "server-campaign-dxf-inventory", "server-sip-r5-routes", "web-stage-source-contracts", "other-full-control"]
    suites = [g.Suite(name, name, "script", tmp_path, ["fixture"], None) for name in names]
    seen = []
    def run(suite, *_args, **_kwargs):
        seen.append(suite.id)
        return g.Result(suite, "PASS", "-", 0.01)
    monkeypatch.setattr(g, "run_suite_guarded", run)
    monkeypatch.setattr(g, "record_attempt", lambda *_args: None)
    argv = ["/trusted/base/ci.sh", "--heavy-prerequisites"]
    def prerequisites(command, **kwargs):
        assert command == argv
        assert set(kwargs) == {"cwd", "check", "env"}
        assert kwargs["cwd"] == g.REPO
        assert kwargs["check"] is False
        assert kwargs["env"].get("LEAF_CI_WEB_FAMILY_REQUIRED") == "1"
        seen.append("heavy-prerequisites")
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(g.subprocess, "run", prerequisites)
    results, attempts = g.run_suites_parallel(suites, tmp_path, 1, 0, True,
                                             early_feedback=True, before_heavy_command=argv)
    assert [r.suite.id for r in results] == names
    assert set(attempts) == set(names) and set(attempts.values()) == {1}
    assert len(seen) == len(names) + 1
    assert max(seen.index(name) for name in g._EARLY_FEEDBACK_SUITES if name in names) < seen.index("heavy-prerequisites")
    assert seen.index("heavy-prerequisites") < seen.index("web-build")
    assert seen.index("web-build") < seen.index("web-studio-panels-proof")


def test_ordinary_phased_run_streams_scrubbed_results(tmp_path, monkeypatch, capsys):
    g = _load_runner()
    suites = [g.Suite(name, name, "script", tmp_path, ["fixture"], None)
              for name in ["ordinary-pass", "ordinary-fail"]]

    def run(suite, *_args, **_kwargs):
        if suite.id == "ordinary-fail":
            return g.Result(suite, "FAIL", "err", 0.01, note="token=abc123")
        return g.Result(suite, "PASS", "-", 0.01)

    monkeypatch.setattr(g, "run_suite_guarded", run)
    monkeypatch.setattr(g, "record_attempt", lambda *_args: None)
    g.run_suites_parallel(suites, tmp_path, 2, 0, False, early_feedback=False)
    lines = capsys.readouterr().out.splitlines()
    streamed = [line for line in lines if line.startswith("GATE_RESULT ")]
    assert len(streamed) == 2
    assert any(line.startswith("GATE_RESULT id=ordinary-pass status=PASS ") for line in streamed)
    failed = next(line for line in streamed if line.startswith("GATE_RESULT id=ordinary-fail status=FAIL "))
    assert "note=token=[redacted]" in failed
    assert "abc123" not in "\n".join(streamed)
    rows = [line for line in lines if line.startswith("  ... ")]
    assert [line.split()[1] for line in rows] == [suite.id for suite in suites]
    assert max(lines.index(line) for line in streamed) < min(lines.index(line) for line in rows)


def test_ordinary_phased_run_streams_and_still_honors_conflict_locks(tmp_path, monkeypatch, capsys):
    g = _load_runner()
    suites = [g.Suite(name, name, "script", g.WEB, ["npm", "test"], None)
              for name in ["ordinary-web-first", "ordinary-web-second"]]
    assert all(g.conflict_resources(suite) == {"web-tree"} for suite in suites)
    lock = threading.Lock()
    active = peak = 0
    events = []

    def run(suite, *_args, **_kwargs):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            events.append((suite.id, "enter"))
        try:
            time.sleep(0.02)
            return g.Result(suite, "PASS", "-", 0.02)
        finally:
            with lock:
                events.append((suite.id, "exit"))
                active -= 1

    monkeypatch.setattr(g, "run_suite_guarded", run)
    monkeypatch.setattr(g, "record_attempt", lambda *_args: None)
    results, _ = g.run_suites_parallel(suites, tmp_path, 2, 0, False, early_feedback=False)
    assert all(result.status == "PASS" for result in results)
    assert active == 0 and peak == 1
    assert events == [(suite.id, event) for suite in suites for event in ("enter", "exit")]
    output = capsys.readouterr().out
    for suite in suites:
        assert f"GATE_RESULT id={suite.id} status=PASS" in output


def test_ordinary_phased_run_streams_before_the_slowest_suite_finishes(tmp_path, monkeypatch, capsys):
    g = _load_runner()
    finished_fast = threading.Event()
    release = threading.Event()
    finished_slow = threading.Event()
    slow = g.Suite("ordinary-slow", "slow", "script", tmp_path, ["fixture"], None)
    fast = g.Suite("ordinary-fast", "fast", "script", tmp_path, ["fixture"], None)

    def run(suite, *_args, **_kwargs):
        if suite.id == slow.id:
            assert release.wait(5), "test did not release slow suite"
            finished_slow.set()
        else:
            finished_fast.set()
        return g.Result(suite, "PASS", "-", 0.01)

    monkeypatch.setattr(g, "run_suite_guarded", run)
    monkeypatch.setattr(g, "record_attempt", lambda *_args: None)
    thread = threading.Thread(target=lambda: g.run_suites_parallel(
        [slow, fast], tmp_path, 2, 0, False, early_feedback=False))
    thread.start()
    try:
        assert finished_fast.wait(5)
        deadline = time.monotonic() + 5
        output = ""
        while "GATE_RESULT id=ordinary-fast status=PASS" not in output and time.monotonic() < deadline:
            output += capsys.readouterr().out
            time.sleep(0.01)
        assert "GATE_RESULT id=ordinary-fast status=PASS" in output
        assert not finished_slow.is_set(), "report must precede the slow suite finishing"
        assert thread.is_alive()
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()


def test_early_failure_is_visible_while_another_cheap_check_is_running(tmp_path, monkeypatch, capsys):
    g = _load_runner()
    failed = threading.Event()
    release = threading.Event()
    slow = g.Suite("server-campaign-dxf-inventory", "slow cheap", "script", tmp_path, ["fixture"], None)
    fast = g.Suite("harness-tsc-noemit", "fast red", "script", tmp_path, ["fixture"], None)
    def run(suite, *_args, **_kwargs):
        if suite.id == slow.id:
            assert release.wait(5), "test did not release second cheap check"
            return g.Result(suite, "PASS", "-", 0.01)
        failed.set()
        return g.Result(suite, "FAIL", "err", 0.01, note="actionable fixture.ts type error")
    monkeypatch.setattr(g, "run_suite_guarded", run)
    monkeypatch.setattr(g, "record_attempt", lambda *_args: None)
    thread = threading.Thread(target=lambda: g.run_suites_parallel([slow, fast], tmp_path, 2, 0, True,
                                                                  early_feedback=True))
    thread.start()
    try:
        assert failed.wait(5)
        deadline = time.monotonic() + 5
        output = ""
        while "GATE_RESULT id=harness-tsc-noemit status=FAIL" not in output and time.monotonic() < deadline:
            output += capsys.readouterr().out
            time.sleep(0.01)
        assert "actionable fixture.ts type error" in output
        assert thread.is_alive(), "report must precede the other cheap check finishing"
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()


def test_heavy_prerequisite_failure_preserves_cheap_results_and_cannot_pass(tmp_path, monkeypatch):
    g = _load_runner()
    cheap = g.Suite("harness-tsc-noemit", "cheap", "script", tmp_path, ["fixture"], None)
    heavy = g.Suite("web-build", "heavy", "script", tmp_path, ["fixture"], None)
    seen = []
    def run(suite, *_args, **_kwargs):
        seen.append(suite.id)
        return g.Result(suite, "PASS", "-", 0.01)
    monkeypatch.setattr(g, "run_suite_guarded", run)
    monkeypatch.setattr(g, "record_attempt", lambda *_args: None)
    monkeypatch.setattr(g.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(returncode=17))
    with pytest.raises(g.HeavyPrerequisitesFailed) as raised:
        g.run_suites_parallel([heavy, cheap], tmp_path, 2, 0, True,
                              early_feedback=True, before_heavy_command=["trusted-ci"])
    assert raised.value.status == 17
    assert seen == [cheap.id]
    assert raised.value.completed[cheap.id][0].status == "PASS"


def test_web_build_suite_reuses_ci_prerequisite_bundle():
    g = _load_runner()
    by_id = {suite.id: suite for suite in g.build_suites()}
    build = by_id["web-build"]
    assert build.argv[-4:] == ["run", "build", "--", "--reuse-ci-prebuilt"]
    assert "npm/npx" in g.serial_suite_reason(build)
    contract = by_id["web-ci-prebuilt-contract"]
    assert contract.cwd == g.WEB
    assert contract.argv == ["node", "--test", "scripts/ci-prebuilt.test.mjs"]
    source = (REPO / ".codebuild/ci.sh").read_text()
    receipt_line = next(line for line in source.splitlines()
                        if line.startswith("export LEAF_WEB_PREBUILT_RECEIPT="))
    gate_line = next(line for line in source.splitlines()
                     if line.startswith("python scripts/run-all-gates.py --jobs"))
    assert source.index(receipt_line) < source.index(gate_line)
    entry = source[source.index('if [[ "${1:-}" == --heavy-prerequisites'):
                   source.index('# Freeze policy before any candidate installation')]
    assert receipt_line not in entry
    wrapper = (g.WEB / "scripts/next-build.mjs").read_text()
    assert "--reuse-ci-prebuilt" in wrapper
    assert "LEAF_WEB_PREBUILT_RECEIPT" in wrapper
    assert "LEAF_WEB_REUSE_CI_PREBUILT" in wrapper


def test_web_staging_fixes_reuses_ci_prerequisite_bundle_via_env(tmp_path, monkeypatch):
    g = _load_runner()
    suite = next(s for s in g.build_suites() if s.id == "web-staging-fixes-check")
    captured = []

    def child(_argv, **kwargs):
        captured.append(kwargs["env"])
        return SimpleNamespace(returncode=0, stdout="ok\n", stderr="")

    monkeypatch.setattr(g.subprocess, "run", child)
    result = g.run_suite(suite, tmp_path, reporting_disabled=True)
    assert result.status == "PASS"
    assert len(captured) == 1
    assert captured[0].get("LEAF_WEB_REUSE_CI_PREBUILT") == "1"


def test_early_feedback_shell_uses_exact_trusted_script_and_one_gate_invocation():
    source = (REPO / ".codebuild/ci.sh").read_text()
    assert 'LEAF_CI_SCRIPT_PATH="$(realpath "${BASH_SOURCE[0]}")"' in source
    line = next(line for line in source.splitlines() if line.startswith("python scripts/run-all-gates.py --jobs"))
    assert source.rindex('export PYTHONUNBUFFERED=1', 0, source.index(line)) < source.index(line)
    assert '--early-feedback' in line and '--retry 0' in line
    assert '--fail-fast' in line or ('"${gate_fail_fast_args[@]}"' in line
                                     and 'gate_fail_fast_args=(--fail-fast)' in source)
    assert '--before-heavy-command bash "$LEAF_CI_SCRIPT_PATH" --heavy-prerequisites' in line
    assert '"${only_args[@]}"' in line
    entry = source[source.index('if [[ "${1:-}" == --heavy-prerequisites') : source.index('# Freeze policy before any candidate installation')]
    assert 'npm run build' in entry and 'check_license_fence.py --self-test' in entry
    assert 'install_ci_browser npx playwright' in entry and 'install_ci_browser python -m playwright' in entry
    assert 'for attempt in 1 2' not in entry
    assert entry.count('"$@" install --with-deps chromium') == 1
    assert entry.count('"$@" install chromium') == 1
    browser_block = entry.split('# LEAF_CI_BROWSER_INSTALL_BEGIN\n', 1)[1].split(
        '# LEAF_CI_BROWSER_INSTALL_END', 1)[0]
    assert 'browser_deps_timeout_s=420' in browser_block.splitlines()
    assert 'browser_launch_check_timeout_s=60' in browser_block.splitlines()
    launch_check = ('timeout --kill-after=15 "$browser_launch_check_timeout_s" '
                    '"$@" pdf about:blank "$launch_file"')
    dependency_install = ('timeout --kill-after=15 "$browser_deps_timeout_s" '
                          '"$@" install --with-deps chromium')
    assert browser_block.index('"$@" install chromium') < browser_block.index(launch_check)
    assert browser_block.index(launch_check) < browser_block.index(dependency_install)



def test_early_feedback_heavy_setup_failure_main_writes_partial_evidence_not_green(tmp_path, monkeypatch):
    g = _load_runner()
    suites = [g.Suite(name, name, "script", tmp_path, ["fixture"], None)
              for name in ["harness-tsc-noemit", "web-build"]]
    monkeypatch.setattr(g, "build_suites", lambda: suites)
    monkeypatch.setattr(g, "AUTHORED_TOOLS", tmp_path / "authored_tools.json")
    monkeypatch.setattr(g, "migrate_gate_database", lambda _suites: "")
    monkeypatch.setattr(g, "run_suite_guarded", lambda suite, *_args, **_kwargs:
                        g.Result(suite, "PASS", "-", 0.01))
    monkeypatch.setattr(g, "record_attempt", lambda *_args: None)
    monkeypatch.setattr(g.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(returncode=17))
    output = tmp_path / "result.json"
    monkeypatch.setattr(sys, "argv", ["run-all-gates.py", "--early-feedback", "--jobs", "1",
                                     "--result-json", str(output), "--log-dir", str(tmp_path),
                                     "--before-heavy-command", "trusted-ci"])
    assert g.main() == 1
    document = json.loads(output.read_text())
    assert len(document["results"]) == 1
    assert document["results"][0]["id"] == "harness-tsc-noemit"
    assert document["results"][0]["status"] == "PASS"
    assert document["any_fail"] is True



def test_early_feedback_actual_trusted_heavy_entry_preserves_producers(tmp_path):
    g = _load_runner()
    bash = g._bash()
    bins = tmp_path / "bin"
    bins.mkdir()
    (tmp_path / "web").mkdir()
    trace = tmp_path / "trace.log"
    for name in ("npm", "npx", "python"):
        script = bins / name
        script.write_text("#!/usr/bin/env bash\n"
                          "printf '%s %s\\n' \"$(basename \"$0\")\" \"$*\" >> \"$FIXTURE_TRACE\"\n"
                          "if [[ \"${FIXTURE_FAIL_LAUNCH:-0}\" == 1 && \"$*\" == *'pdf about:blank '* ]]; then exit 18; fi\n"
                          "if [[ \"${FIXTURE_FAIL_DEPS:-0}\" == 1 && \"$*\" == *'install --with-deps chromium' ]]; then exit 19; fi\n",
                          encoding="utf-8", newline="\n")
        script.chmod(0o755)
    def shell_path(path):
        text = path.resolve().as_posix()
        return "/" + text[0].lower() + text[2:] if os.name == "nt" else text
    def run(shard=None, fail_launch=False, fail_deps=False):
        trace.unlink(missing_ok=True)
        env = dict(os.environ, CODEBUILD_SRC_DIR=shell_path(tmp_path), FIXTURE_BIN=shell_path(bins),
                   FIXTURE_TRACE=shell_path(trace), CI_SCRIPT=shell_path(REPO / ".codebuild/ci.sh"),
                   FIXTURE_FAIL_LAUNCH=str(int(fail_launch)),
                   FIXTURE_FAIL_DEPS=str(int(fail_deps)))
        for key in ("CI_SHARD_TOTAL", "CI_SHARD_INDEX", "LEAF_CI_CACHE_DIR",
                    "LEAF_CI_CACHE_WRITABLE", "LEAF_DEP_CACHE_HELPER", "LEAF_DEP_CACHE_OFF",
                    "PLAYWRIGHT_BROWSERS_PATH"):
            env.pop(key, None)
        if shard is not None:
            env.update(CI_SHARD_TOTAL="2", CI_SHARD_INDEX=str(shard))
        result = subprocess.run([bash, "--noprofile", "--norc", "-c",
                                 'export PATH="$FIXTURE_BIN:$PATH"; exec bash "$CI_SCRIPT" --heavy-prerequisites'],
                                env=env, capture_output=True, text=True, timeout=15)
        assert result.returncode == 0, result.stdout + result.stderr
        # Normalize only the random PDF destination, preserving the launch call.
        return [re.sub(r"(pdf about:blank) .*$", r"\1 <temp>", call)
                for call in trace.read_text().splitlines()]
    license_checks = ["npm run build", "python scripts/check_license_fence.py --self-test",
                      "python scripts/check_license_fence.py ."]
    browsers = ["npx playwright install chromium", "npx playwright pdf about:blank <temp>",
                "python -m playwright install chromium", "python -m playwright pdf about:blank <temp>"]
    calls = run()
    assert [call for call in calls if call in license_checks] == license_checks
    assert [call for call in calls if call in browsers] == browsers
    assert sorted(calls) == sorted(license_checks + browsers)
    assert run(shard=1) == browsers
    expected_browsers = [*browsers[:2], "npx playwright install --with-deps chromium",
                         *browsers[2:], "python -m playwright install --with-deps chromium"]
    for fail_deps in (False, True):
        calls = run(fail_launch=True, fail_deps=fail_deps)
        assert [call for call in calls if call in license_checks] == license_checks
        assert [call for call in calls if call in expected_browsers] == expected_browsers
        assert sorted(calls) == sorted(license_checks + expected_browsers)


_SIP_EARLY_POLICY_IDS = (
    "server-sip-r3b-chain", "server-sip-r4-jobs", "server-sip-r5-policy",
    "server-sip-r3c-multi-add",
    "server-sip-r3d-conductors", "server-sip-r3e-groups",
    "server-start-leaf-harness-config",
)


@pytest.mark.parametrize("fail_fast", [False, True])
@pytest.mark.parametrize("smoke_status", ["PASS", "FAIL", "UNAVAILABLE", "SKIP"])
def test_service_smoke_phase_barrier_and_full_control_parity(tmp_path, monkeypatch, capsys, fail_fast, smoke_status):
    g = _load_runner()
    names = ["other-full-control", "web-build", "web-page-service-smoke",
             "harness-tsc-noemit", "server-campaign-dxf-inventory"]
    suites = [g.Suite(name, name, "script", tmp_path, ["fixture"], None) for name in names]
    seen = []
    def run(suite, *_args, **_kwargs):
        seen.append(suite.id)
        return g.Result(suite, smoke_status if suite.id == "web-page-service-smoke" else "PASS",
                        "-", 0.01, note="fixture diagnostics")
    def prerequisites(*_args, **_kwargs):
        seen.append("prerequisites")
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(g, "run_suite_guarded", run)
    monkeypatch.setattr(g, "record_attempt", lambda *_args: None)
    monkeypatch.setattr(g.subprocess, "run", prerequisites)
    results, attempts = g.run_suites_parallel(suites, tmp_path, 1, 3, fail_fast,
        early_feedback=True, before_heavy_command=["trusted-ci"])
    expected = ["harness-tsc-noemit", "server-campaign-dxf-inventory", "prerequisites", "web-page-service-smoke"]
    if smoke_status == "PASS":
        expected += ["web-build", "other-full-control"]
        assert [r.suite.id for r in results] == names
    else:
        assert "heavy_started=0" in capsys.readouterr().out
        assert next(r for r in results if r.suite.id == "web-page-service-smoke").status != "PASS"
    assert seen == expected
    assert set(attempts.values()) == {1}
    assert len(seen) == len(set(seen))


@pytest.mark.parametrize("fail_fast", [False, True])
def test_service_smoke_early_red_collects_both_failures(tmp_path, monkeypatch, capsys, fail_fast):
    g = _load_runner()
    names = ["web-page-service-smoke", "web-build", "harness-tsc-noemit", "server-campaign-dxf-inventory"]
    suites = [g.Suite(name, name, "script", tmp_path, ["fixture"], None) for name in names]
    seen = []
    def run(suite, *_args, **_kwargs):
        seen.append(suite.id)
        return g.Result(suite, "FAIL", "err", 0.01, note=f"independent error {suite.id}")
    monkeypatch.setattr(g, "run_suite_guarded", run)
    monkeypatch.setattr(g, "record_attempt", lambda *_args: None)
    monkeypatch.setattr(g.subprocess, "run", lambda *_args, **_kwargs: pytest.fail("prerequisites started"))
    results, attempts = g.run_suites_parallel(suites, tmp_path, 2, 3, fail_fast,
        early_feedback=True, before_heavy_command=["trusted-ci"])
    assert set(seen) == set(names[2:]) and len(seen) == 2
    assert len(results) == 2 and set(attempts.values()) == {1}
    output = capsys.readouterr().out
    for name in names[2:]:
        assert f"GATE_RESULT id={name} status=FAIL" in output
        assert f"independent error {name}" in output


def test_service_smoke_prerequisite_failure_starts_no_service(tmp_path, monkeypatch):
    g = _load_runner()
    names = ["web-page-service-smoke", "web-build", "harness-tsc-noemit"]
    suites = [g.Suite(name, name, "script", tmp_path, ["fixture"], None) for name in names]
    seen = []
    def run(suite, *_args, **_kwargs):
        seen.append(suite.id)
        return g.Result(suite, "PASS", "-", 0.01)
    monkeypatch.setattr(g, "run_suite_guarded", run)
    monkeypatch.setattr(g, "record_attempt", lambda *_args: None)
    monkeypatch.setattr(g.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(returncode=17))
    with pytest.raises(g.HeavyPrerequisitesFailed) as raised:
        g.run_suites_parallel(suites, tmp_path, 2, 0, False,
            early_feedback=True, before_heavy_command=["trusted-ci"])
    assert raised.value.status == 17 and seen == ["harness-tsc-noemit"]


def test_service_smoke_row_registration_is_unique_and_mandatory():
    g = _load_runner()
    suites = g.build_suites()
    rows = [s for s in suites if s.id == "web-page-service-smoke"]
    assert len(rows) == 1
    row = rows[0]
    assert row.cwd == g.WEB and row.timeout_s == 600
    assert row.uses_database and row.db_gated and row.requires_linux
    assert not row.opt_in_env and not row.db_deferred
    assert row.id not in g._EARLY_FEEDBACK_SUITES and len(g._EARLY_FEEDBACK_SUITES) == 15
    assert "web-stage-source-contracts" in g._EARLY_FEEDBACK_SUITES
    assert "test-hygiene-check" in g._EARLY_FEEDBACK_SUITES
    assert not ({"server-sip-r6-routes", "gate-runner-selftest", "web-app-wiring"} & g._EARLY_FEEDBACK_SUITES)
    assert row.argv[1:] == ["--no-install", "playwright", "test", "--config", "playwright.page-service.config.mjs", "--workers=1"]
    assert all(not any("page-service.config" in arg or "project-page.service" in arg for arg in s.argv)
               for s in suites if s.id != row.id)
    manifest = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text())
    assert manifest["mandatory_suite_ids"].count(row.id) == 1
    # The new filename cannot be collected by existing Playwright default patterns.
    assert not re.search(r"\.(spec|test)\.", "project-page.service.mjs")


def test_service_smoke_non_linux_row_is_unavailable_before_database_probe(tmp_path, monkeypatch):
    g = _load_runner()
    row = next(s for s in g.build_suites() if s.id == "web-page-service-smoke")
    monkeypatch.setattr(g.sys, "platform", "darwin")
    monkeypatch.setattr(g, "probe_platform_db", lambda: pytest.fail("database probe on wrong OS"))
    result = g.run_suite(row, tmp_path)
    assert result.status == "UNAVAILABLE"
    assert "linux-only service smoke" in result.note
    assert result.log_path.read_text().strip() == result.note


@pytest.mark.parametrize("early", [False, True])
def test_service_smoke_non_linux_row_main_fails_and_blocks_serial_heavy(tmp_path, monkeypatch, early):
    g = _load_runner()
    smoke = g.Suite("web-page-service-smoke", "smoke", "script", tmp_path, ["fixture"], None, requires_linux=True)
    heavy = g.Suite("web-build", "heavy", "script", tmp_path, ["fixture"], None)
    monkeypatch.setattr(g, "build_suites", lambda: [heavy, smoke])
    monkeypatch.setattr(g, "migrate_gate_database", lambda _suites: None)
    monkeypatch.setattr(g.sys, "platform", "darwin")
    monkeypatch.setattr(g.subprocess, "run", lambda *_args, **_kwargs: pytest.fail("heavy child started"))
    monkeypatch.setattr(g, "record_attempt", lambda *_args: None)
    output = tmp_path / "result.json"
    monkeypatch.setattr(sys, "argv", ["run-all-gates.py", "--jobs", "1", "--retry", "0",
        "--result-json", str(output), "--log-dir", str(tmp_path)] + (["--early-feedback"] if early else []))
    assert g.main() == 1
    document = json.loads(output.read_text())
    assert document["any_fail"] is True
    assert [(r["id"], r["status"]) for r in document["results"]] == [(smoke.id, "UNAVAILABLE")]


def _load_page_smoke_producer():
    spec = importlib.util.spec_from_file_location("page_smoke_producer", SCRIPTS / "page_editor_service_smoke.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("host,database,code,marker", [
    ("win32", "postgresql://inert", 2, "LINUX_REQUIRED"),
    ("darwin", "", 2, "LINUX_REQUIRED"),
    ("linux", "", 3, "DATABASE_REQUIRED"),
    ("linux", "  ", 3, "DATABASE_REQUIRED"),
])
def test_producer_rejects_before_optional_imports(monkeypatch, capsys, host, database, code, marker):
    producer = _load_page_smoke_producer()
    monkeypatch.setattr(producer.sys, "platform", host)
    monkeypatch.setenv("DATABASE_URL", database)
    monkeypatch.setattr(producer, "load_package", lambda *_args: pytest.fail("optional imports reached"))
    monkeypatch.setattr(producer, "scrubber", lambda *_args: pytest.fail("logging reached"))
    assert producer.main([]) == code
    assert f"PAGE_SMOKE {marker}" in capsys.readouterr().err


def test_service_smoke_retains_redacted_producer_failure(tmp_path, monkeypatch):
    g = _load_runner()
    row = g.Suite("web-page-service-smoke", "smoke", "script", tmp_path, ["fixture"], None)
    secret = "postgresql://fixture:very-private-password@127.0.0.1/smoke"
    def child(*_args, **kwargs):
        directory = Path(kwargs["env"]["LEAF_PAGE_SMOKE_DIR"])
        (directory / "server.log").write_text(f"PAGE_SMOKE START_OR_RUN_FAILED\nConnection refused: {secret}\n")
        return SimpleNamespace(returncode=1, stdout="WebServer failed to start", stderr="")
    monkeypatch.setattr(g.subprocess, "run", child)
    result = g.run_suite(row, tmp_path, reporting_disabled=True)
    assert result.status == "FAIL"
    log = result.log_path.read_text()
    assert "Connection refused" in log and "START_OR_RUN_FAILED" in log
    assert "very-private-password" not in log and "[redacted]" in log


def test_service_smoke_producer_logs_startup_exception_without_stdout(tmp_path, monkeypatch, capsys):
    producer = _load_page_smoke_producer()
    g = _load_runner()
    monkeypatch.setattr(producer.sys, "platform", "linux")
    monkeypatch.setenv("DATABASE_URL", "postgresql://fixture:private-password@localhost/smoke")
    monkeypatch.setattr(producer, "scrubber", lambda *_args: g.scrub_evidence)
    # Avoid altering the test harness's global logging handlers.
    monkeypatch.setattr(producer.logging, "basicConfig", lambda **_kwargs: None)
    def fail(*_args):
        raise RuntimeError("migration refused " + os.environ["DATABASE_URL"])
    monkeypatch.setattr(producer, "serve", fail)
    ready, log = tmp_path / "ready.json", tmp_path / "server.log"
    assert producer.main(["--port", "8189", "--ready-file", str(ready), "--log-file", str(log)]) == 1
    assert not ready.exists()
    assert "migration refused" in log.read_text() and "private-password" not in log.read_text()
    assert capsys.readouterr().out == ""


def test_service_smoke_producer_mount_seed_and_atomic_ready(tmp_path, monkeypatch):
    import asyncio
    import uuid
    producer = _load_page_smoke_producer()
    ready = tmp_path / "ready.json"
    org_id, binding_id, project_id = (uuid.uuid4() for _ in range(3))
    calls = []
    router = object()
    def org(**kwargs):
        assert isinstance(kwargs["org_id"], uuid.UUID)
        assert kwargs["name"].startswith("Page service smoke ")
        calls.append("org")
        return SimpleNamespace(org_id=org_id)
    def binding(org, provider, subject, **kwargs):
        assert org == org_id and provider == "auth0" and uuid.UUID(subject)
        assert kwargs == {"role": "owner"}
        calls.append("binding")
        return SimpleNamespace(binding_id=binding_id)
    def project(org, actor, **kwargs):
        assert (org, actor) == (org_id, binding_id) and uuid.UUID(kwargs["idempotency_key"])
        calls.append("project")
        return {"project": {"project_id": str(project_id)}}
    class App:
        def include_router(self, value):
            assert value is router
            calls.append("router")
    class Server:
        def __init__(self, config):
            assert config.host == "127.0.0.1" and config.port == 8189
            assert config.timeout_graceful_shutdown == 10
            self.started = False
        async def startup(self, sockets=None):
            assert not ready.exists(), "ready must follow socket startup"
            self.started = True
        def run(self):
            asyncio.run(self.startup())
            document = json.loads(ready.read_text())
            assert set(document) == {"schema", "api_origin", "org_id", "binding_id", "project_id", "project_name"}
            assert document["schema"] == "leaf.page-smoke.v1"
            assert document["api_origin"] == "http://127.0.0.1:8189"
            assert (document["org_id"], document["binding_id"], document["project_id"]) == tuple(map(str, (org_id, binding_id, project_id)))
            assert not list(tmp_path.glob("*.tmp"))
            calls.append("ready")
    monkeypatch.setattr(producer, "load_package", lambda *_args: None)
    monkeypatch.setitem(sys.modules, "leaf_platform", SimpleNamespace(
        db=SimpleNamespace(apply_migration=lambda: calls.append("migration"), reset_pool=lambda: calls.append("reset")),
        store=SimpleNamespace(create_org=org, create_identity_binding=binding),
        project_lifecycle=SimpleNamespace(create_blank_project=project)))
    monkeypatch.setitem(sys.modules, "leaf_platform.api", SimpleNamespace(router=router))
    monkeypatch.setitem(sys.modules, "fastapi", SimpleNamespace(FastAPI=App))
    monkeypatch.setitem(sys.modules, "uvicorn", SimpleNamespace(Server=Server, Config=lambda app, **kwargs: SimpleNamespace(**kwargs)))
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    producer.serve(SimpleNamespace(port=8189, ready_file=ready), time.monotonic())
    assert os.environ["LEAF_AUTH_LIVE"] == "0"
    assert calls == ["migration", "org", "binding", "project", "router", "ready", "reset"]
    assert not ready.exists(), "normal shutdown must remove readiness"


def test_service_smoke_log_scrubs_split_writes(monkeypatch):
    import io
    producer = _load_page_smoke_producer()
    stream = io.StringIO()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    log = producer.RedactedLog(stream, _load_runner().scrub_evidence)
    log.write("password=")
    log.write("private-value")
    log.write("\nConnection refused\n")
    assert "private-value" not in stream.getvalue()
    assert "Connection refused" in stream.getvalue()


@pytest.mark.parametrize("suite_id", _SIP_EARLY_POLICY_IDS)
def test_sip_policy_feedback_red_blocks_heavy_without_retries(suite_id, tmp_path, monkeypatch, capsys):
    g = _load_runner()
    found = [suite for suite in g.build_suites() if suite.id == suite_id]
    assert len(found) == 1
    cheap = found[0]
    assert suite_id in g._EARLY_FEEDBACK_SUITES
    assert cheap.kind == "pytest" and cheap.cwd == g.SERVER
    assert not cheap.db_gated and not cheap.uses_database and not cheap.reset_authored
    assert not cheap.opt_in_env
    assert "harness-vitest" not in g._EARLY_FEEDBACK_SUITES
    heavy = g.Suite("web-build", "heavy writer", "script", tmp_path, ["fixture"], None)
    seen = []
    def run(suite, *_args, **_kwargs):
        seen.append(suite.id)
        return g.Result(suite, "FAIL", "err", 0.01, note="fixture authority/registry mismatch")
    monkeypatch.setattr(g, "run_suite_guarded", run)
    monkeypatch.setattr(g, "record_attempt", lambda *_args: None)
    monkeypatch.setattr(g.subprocess, "run", lambda *_args, **_kwargs: pytest.fail("heavy setup admitted"))
    results, attempts = g.run_suites_parallel([heavy, cheap], tmp_path, 2, 2, True,
                                             early_feedback=True,
                                             before_heavy_command=["trusted-ci"])
    assert seen == [suite_id] and attempts == {suite_id: 1}
    assert [result.suite.id for result in results] == [suite_id]
    assert results[0].status == "FAIL"
    output = capsys.readouterr().out
    assert f"GATE_RESULT id={suite_id} status=FAIL" in output
    assert "heavy_started=0" in output


def test_sip_policy_feedback_green_runs_each_selected_control_once(tmp_path, monkeypatch):
    g = _load_runner()
    cheap = [suite for suite in g.build_suites() if suite.id in _SIP_EARLY_POLICY_IDS]
    assert len(cheap) == len(_SIP_EARLY_POLICY_IDS)
    heavy = g.Suite("web-build", "heavy writer", "script", tmp_path, ["fixture"], None)
    suites, seen = [heavy, *cheap], []
    def run(suite, *_args, **_kwargs):
        seen.append(suite.id)
        return g.Result(suite, "PASS", "-", 0.01)
    monkeypatch.setattr(g, "run_suite_guarded", run)
    monkeypatch.setattr(g, "record_attempt", lambda *_args: None)
    results, attempts = g.run_suites_parallel(suites, tmp_path, 3, 0, True, early_feedback=True)
    assert [result.suite.id for result in results] == [suite.id for suite in suites]
    assert len(seen) == len(suites) and len(set(seen)) == len(seen)
    assert set(attempts) == set(seen) and set(attempts.values()) == {1}
    assert seen[-1] == heavy.id


def test_failed_log_retention_actual_producer_size(tmp_path):
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [])
    # Synthetic producer-shaped result, not evidence of a live CI run.
    payload = {"results": [{"id": "red", "status": "FAIL", "attempts": 1,
                            "test_report": {"output": ""}}]}
    target_bytes = 2349222
    payload["results"][0]["test_report"]["output"] = "x" * (
        target_bytes - len(json.dumps(payload).encode("utf-8")))
    result.write_bytes(json.dumps(payload).encode("utf-8"))
    assert result.stat().st_size == target_bytes
    assert target_bytes > 2 * 1024 * 1024
    (logs / "red.log").write_bytes(b"actionable failed stack\n")
    manifest = helper.retain_failed_logs(result, logs, output)
    assert manifest["failed_suites"] == manifest["copied_files"] == 1
    assert manifest["files"][0]["status"] == "copied"
    assert (output / "red.log").read_bytes() == b"actionable failed stack\n"
    assert json.loads((output / "manifest.json").read_text()) == manifest



def test_failed_log_retention_above_eight_mib_refused(tmp_path):
    helper = _failed_log_retention_helper()
    result, logs, output = _failed_log_retention_inputs(tmp_path, [])
    assert helper.RESULT_LIMIT == 8 * 1024 * 1024
    payload = {"results": [{"id": "red", "status": "FAIL",
                            "test_report": {"output": "x" * (8 * 1024 * 1024)}}]}
    result.write_bytes(json.dumps(payload).encode("utf-8"))
    assert result.stat().st_size > helper.RESULT_LIMIT
    (logs / "red.log").write_bytes(b"do not copy refused input")
    with pytest.raises(ValueError, match="result_too_large"):
        helper.retain_failed_logs(result, logs, output)
    assert not output.exists()
    assert (logs / "red.log").read_bytes() == b"do not copy refused input"


def _make_tiny_pytest_suite(g, suite_id, cwd, rel_file, expected):
    return g.Suite(suite_id, suite_id, "pytest", cwd, g._py_pytest(rel_file), expected)


def test_batch_tiny_pytest_runs_passing_suites_in_one_subprocess_with_exact_rows_and_gate_results(
    tmp_path, monkeypatch, capsys
):
    g = _load_runner()
    monkeypatch.delenv("LEAF_READSET_DIR", raising=False)
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    monkeypatch.delenv("LEAF_PROCESS_CAPTURE", raising=False)
    monkeypatch.delenv("LEAF_BATCH_TINY_PYTEST", raising=False)
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_alpha.py").write_text(
        "def test_a1(): assert True\ndef test_a2(): assert 1 + 1 == 2\n", encoding="utf-8")
    (tests_dir / "test_beta.py").write_text(
        "def test_b1(): assert True\ndef test_b2(): assert True\ndef test_b3(): assert True\n",
        encoding="utf-8")
    (tests_dir / "test_gamma.py").write_text(
        "def test_g1(): assert 'ok' == 'ok'\n", encoding="utf-8")
    suites = [
        _make_tiny_pytest_suite(g, "tiny-alpha", tmp_path, "tests/test_alpha.py", 2),
        _make_tiny_pytest_suite(g, "tiny-beta", tmp_path, "tests/test_beta.py", 3),
        _make_tiny_pytest_suite(g, "tiny-gamma", tmp_path, "tests/test_gamma.py", 1),
    ]
    spawns = []
    real_run = g.subprocess.run
    def spy_run(cmd, *args, **kwargs):
        spawns.append(list(cmd) if isinstance(cmd, (list, tuple)) else [cmd])
        return real_run(cmd, *args, **kwargs)
    monkeypatch.setattr(g.subprocess, "run", spy_run)

    log_dir = tmp_path / "logs"
    results, attempts = g.run_suites_parallel(suites, log_dir, jobs=1, retry=0, fail_fast=False)
    out = capsys.readouterr().out
    assert len(spawns) == 1, f"expected 1 batched pytest spawn, got {len(spawns)}: {spawns}"
    assert [r.suite.id for r in results] == ["tiny-alpha", "tiny-beta", "tiny-gamma"]
    assert [(r.status, r.got, g.executed_count(r)) for r in results] == [
        ("PASS", "2", 2), ("PASS", "3", 3), ("PASS", "1", 1),
    ]
    assert attempts == {"tiny-alpha": 1, "tiny-beta": 1, "tiny-gamma": 1}
    for suite in suites:
        assert (log_dir / f"{suite.id}.log").is_file()
        assert f"GATE_RESULT id={suite.id} status=PASS " in out
        attempt_file = log_dir / "attempts" / f"{g.encoded_suite_id(suite.id)}.jsonl"
        rows = [json.loads(ln) for ln in attempt_file.read_text(encoding="utf-8").splitlines()]
        assert len(rows) == 1 and rows[0]["suite_id"] == suite.id and rows[0]["status"] == "PASS"


def test_batch_tiny_pytest_seeded_failure_reruns_individually_and_attributes_single_suite(
    tmp_path, monkeypatch, capsys
):
    g = _load_runner()
    monkeypatch.delenv("LEAF_READSET_DIR", raising=False)
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    monkeypatch.delenv("LEAF_PROCESS_CAPTURE", raising=False)
    monkeypatch.delenv("LEAF_BATCH_TINY_PYTEST", raising=False)
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_ok_one.py").write_text(
        "def test_ok1(): assert True\ndef test_ok2(): assert True\n", encoding="utf-8")
    (tests_dir / "test_seeded_red.py").write_text(
        "def test_pass(): assert True\ndef test_seeded_boom(): assert 1 == 2\n", encoding="utf-8")
    (tests_dir / "test_ok_two.py").write_text(
        "def test_ok3(): assert True\ndef test_ok4(): assert True\n", encoding="utf-8")
    suites = [
        _make_tiny_pytest_suite(g, "tiny-ok-one", tmp_path, "tests/test_ok_one.py", 2),
        _make_tiny_pytest_suite(g, "tiny-seeded-red", tmp_path, "tests/test_seeded_red.py", 2),
        _make_tiny_pytest_suite(g, "tiny-ok-two", tmp_path, "tests/test_ok_two.py", 2),
    ]
    spawns = []
    real_run = g.subprocess.run
    def spy_run(cmd, *args, **kwargs):
        spawns.append(list(cmd) if isinstance(cmd, (list, tuple)) else [cmd])
        return real_run(cmd, *args, **kwargs)
    monkeypatch.setattr(g.subprocess, "run", spy_run)

    log_dir = tmp_path / "logs"
    results, attempts = g.run_suites_parallel(suites, log_dir, jobs=1, retry=0, fail_fast=False)
    out = capsys.readouterr().out
    # 1 batched attempt (failed) + 3 individual reruns for exact single-suite attribution.
    assert len(spawns) == 4, f"expected 1 batch + 3 single reruns, got {len(spawns)}"
    by_id = {r.suite.id: r for r in results}
    assert by_id["tiny-ok-one"].status == "PASS" and by_id["tiny-ok-one"].got == "2"
    assert by_id["tiny-ok-two"].status == "PASS" and by_id["tiny-ok-two"].got == "2"
    red = by_id["tiny-seeded-red"]
    assert red.status == "FAIL"
    assert "1 failed" in red.note
    assert "assert 1 == 2" in (log_dir / "tiny-seeded-red.log").read_text(encoding="utf-8")
    assert attempts == {"tiny-ok-one": 1, "tiny-seeded-red": 1, "tiny-ok-two": 1}
    assert "GATE_RESULT id=tiny-ok-one status=PASS " in out
    assert "GATE_RESULT id=tiny-seeded-red status=FAIL " in out
    assert "GATE_RESULT id=tiny-ok-two status=PASS " in out
    for sid, expected_status in [("tiny-ok-one", "PASS"), ("tiny-seeded-red", "FAIL"), ("tiny-ok-two", "PASS")]:
        attempt_file = log_dir / "attempts" / f"{g.encoded_suite_id(sid)}.jsonl"
        rows = [json.loads(ln) for ln in attempt_file.read_text(encoding="utf-8").splitlines()]
        assert len(rows) == 1 and rows[0]["suite_id"] == sid and rows[0]["status"] == expected_status


def test_batch_tiny_pytest_floor_regression_reruns_and_fails_offending_suite(tmp_path, monkeypatch):
    g = _load_runner()
    monkeypatch.delenv("LEAF_READSET_DIR", raising=False)
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    monkeypatch.delenv("LEAF_PROCESS_CAPTURE", raising=False)
    monkeypatch.delenv("LEAF_BATCH_TINY_PYTEST", raising=False)
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_f1.py").write_text("def test_a(): assert True\n", encoding="utf-8")
    (tests_dir / "test_f2.py").write_text("def test_b(): assert True\n", encoding="utf-8")
    (tests_dir / "test_f3.py").write_text("def test_c(): assert True\n", encoding="utf-8")
    suites = [
        _make_tiny_pytest_suite(g, "tiny-f1", tmp_path, "tests/test_f1.py", 1),
        _make_tiny_pytest_suite(g, "tiny-f2-short", tmp_path, "tests/test_f2.py", 3),
        _make_tiny_pytest_suite(g, "tiny-f3", tmp_path, "tests/test_f3.py", 1),
    ]
    log_dir = tmp_path / "logs"
    results, _ = g.run_suites_parallel(suites, log_dir, jobs=1, retry=0, fail_fast=False)
    by_id = {r.suite.id: r for r in results}
    assert by_id["tiny-f1"].status == "PASS"
    assert by_id["tiny-f3"].status == "PASS"
    assert by_id["tiny-f2-short"].status == "FAIL"
    assert "expected >= 3, got 1" in by_id["tiny-f2-short"].note


def test_batch_tiny_pytest_disabled_when_leaf_readset_dir_is_set(tmp_path, monkeypatch):
    g = _load_runner()
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    monkeypatch.delenv("LEAF_PROCESS_CAPTURE", raising=False)
    monkeypatch.delenv("LEAF_BATCH_TINY_PYTEST", raising=False)
    monkeypatch.setenv("LEAF_READSET_DIR", str(tmp_path / "readsets"))
    assert g._tiny_pytest_batching_enabled() is False

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_r1.py").write_text("def test_1(): assert True\n", encoding="utf-8")
    (tests_dir / "test_r2.py").write_text("def test_2(): assert True\n", encoding="utf-8")
    suites = [
        _make_tiny_pytest_suite(g, "tiny-r1", tmp_path, "tests/test_r1.py", 1),
        _make_tiny_pytest_suite(g, "tiny-r2", tmp_path, "tests/test_r2.py", 1),
    ]
    spawns = []
    real_run = g.subprocess.run
    def spy_run(cmd, *args, **kwargs):
        spawns.append(list(cmd) if isinstance(cmd, (list, tuple)) else [cmd])
        return real_run(cmd, *args, **kwargs)
    monkeypatch.setattr(g.subprocess, "run", spy_run)

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    results, _ = g.run_suites_parallel(suites, log_dir, jobs=1, retry=0, fail_fast=False)
    assert all(r.status == "PASS" for r in results)
    assert len(spawns) == 2, f"LEAF_READSET_DIR must disable batching; saw {len(spawns)} spawns"

    monkeypatch.delenv("LEAF_READSET_DIR", raising=False)
    monkeypatch.setenv("LEAF_BATCH_TINY_PYTEST", "0")
    assert g._tiny_pytest_batching_enabled() is False


def test_batch_tiny_pytest_eligibility_excludes_locked_db_heavy_skip_and_special_suites(tmp_path):
    g = _load_runner()
    suites = g.build_suites()
    eligible = [s for s in suites if g._tiny_pytest_batch_target(s) is not None]
    assert len(eligible) >= 400
    for s in eligible:
        assert s.kind == "pytest"
        assert g.suite_weight(s) < g._TINY_PYTEST_BATCH_MAX_WEIGHT_S
        assert not g.lane_resources(s)
        assert not (s.db_gated or s.uses_database or s.reset_authored or s.requires_linux or s.opt_in_env)
        assert not (s.allowed_skip_reasons or s.database_skip_reasons)
        assert s.id not in g._EARLY_FEEDBACK_SUITES
        assert s.id not in g._SERVICE_SMOKE_SUITES
        assert s.id not in g._PRELUDE_WRITERS
    audited = g.replace(eligible[0], read_audit_dir=tmp_path)
    assert g._tiny_pytest_batch_target(audited) is None


def test_batch_tiny_pytest_real_catalog_server_suites_pass_in_batch(tmp_path, monkeypatch, capsys):
    g = _load_runner()
    monkeypatch.delenv("LEAF_READSET_DIR", raising=False)
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    monkeypatch.delenv("LEAF_PROCESS_CAPTURE", raising=False)
    monkeypatch.delenv("LEAF_BATCH_TINY_PYTEST", raising=False)
    selected = sorted(
        (s for s in g.build_suites()
         if s.cwd == g.SERVER and g._tiny_pytest_batch_target(s) is not None),
        key=lambda s: (g.suite_weight(s), s.expected or 0, s.id),
    )[:6]
    assert len(selected) == 6
    spawns = []
    real_run = g.subprocess.run
    def spy_run(cmd, *args, **kwargs):
        spawns.append(list(cmd) if isinstance(cmd, (list, tuple)) else [cmd])
        return real_run(cmd, *args, **kwargs)
    monkeypatch.setattr(g.subprocess, "run", spy_run)

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    results, attempts = g.run_suites_parallel(selected, log_dir, jobs=2, retry=0, fail_fast=False)
    out = capsys.readouterr().out
    assert all(r.status == "PASS" for r in results), [(r.suite.id, r.status, r.note) for r in results]
    assert len(spawns) <= 2, f"expected <=2 batched spawns for 6 real server suites, got {len(spawns)}"
    assert all(attempts[s.id] == 1 for s in selected)
    for s in selected:
        assert f"GATE_RESULT id={s.id} status=PASS " in out


def test_batch_tiny_pytest_fail_fast_stops_rerun_after_first_failing_suite(tmp_path, monkeypatch):
    g = _load_runner()
    monkeypatch.delenv("LEAF_READSET_DIR", raising=False)
    monkeypatch.delenv("LEAF_GATE_FAULT_INJECT", raising=False)
    monkeypatch.delenv("LEAF_PROCESS_CAPTURE", raising=False)
    monkeypatch.delenv("LEAF_BATCH_TINY_PYTEST", raising=False)
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_ff1.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    (tests_dir / "test_ff2.py").write_text("def test_red(): assert False\n", encoding="utf-8")
    (tests_dir / "test_ff3.py").write_text("def test_after(): assert True\n", encoding="utf-8")
    suites = [
        _make_tiny_pytest_suite(g, "tiny-ff1", tmp_path, "tests/test_ff1.py", 1),
        _make_tiny_pytest_suite(g, "tiny-ff2", tmp_path, "tests/test_ff2.py", 1),
        _make_tiny_pytest_suite(g, "tiny-ff3", tmp_path, "tests/test_ff3.py", 1),
    ]
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    results, _ = g.run_suites_parallel(suites, log_dir, jobs=1, retry=0, fail_fast=True)
    by_id = {r.suite.id: r for r in results}
    assert by_id["tiny-ff1"].status == "PASS"
    assert by_id["tiny-ff2"].status == "FAIL"
    assert "tiny-ff3" not in by_id, "fail_fast must not rerun suites after the first red suite"


# --------------------------------------------------------------------------- #
# Wave 10B: Test-hygiene early gate & Playwright runner regression guards
# --------------------------------------------------------------------------- #
_PLAYWRIGHT_WORKERS_ONE_ALLOWLIST = {
    "web-ios-ship-surface-proof": (
        "playwright.ios.config.mjs boots two distinct flag-off/flag-on servers "
        "and partitions tests across two grep projects; keep allowlisted until parallelized."
    ),
}

_DEV_SERVER_SUITES_ALLOWLIST: dict[str, str] = {}

_WORKERS_ONE_TOKEN_RE = re.compile(r"(?:^|\s)--workers(?:=|\s+)1(?:\s|$)")


def _command_uses_workers_one(argv_or_command) -> bool:
    if isinstance(argv_or_command, str):
        return bool(_WORKERS_ONE_TOKEN_RE.search(argv_or_command))
    tokens = [str(tok) for tok in argv_or_command]
    for idx, tok in enumerate(tokens):
        if tok == "--workers=1":
            return True
        if tok == "--workers" and idx + 1 < len(tokens) and tokens[idx + 1] == "1":
            return True
    return False


def _parse_dev_server_suites(source: str) -> list[str]:
    match = re.search(
        r"export\s+const\s+DEV_SERVER_SUITES\s*=\s*(?:Object\.freeze\s*\(\s*)?\[([^\]]*)\]",
        source,
        re.DOTALL,
    )
    assert match is not None, "could not locate export const DEV_SERVER_SUITES in web/scripts/proof-preview.mjs"
    body = re.sub(r"//[^\n]*", "", match.group(1))
    body = re.sub(r"/\*.*?\*/", "", body, flags=re.DOTALL)
    entries = [m.group(1) for m in re.finditer(r"""['"]([^'"]+)['"]""", body)]
    leftover = re.sub(r"""['"][^'"]+['"]""", "", body).replace(",", "").strip()
    assert not leftover, f"unexpected non-literal token in DEV_SERVER_SUITES: {leftover!r}"
    return entries


def test_playwright_proofs_forbid_new_workers_one_and_dev_server_suites():
    """Wave 10B regression guard: no new `--workers=1` proofs and no unallowlisted DEV_SERVER_SUITES."""
    g = _load_runner()
    package_scripts = json.loads((REPO / "web/package.json").read_text(encoding="utf-8"))["scripts"]
    all_proofs = set(g._BROWSER_DIRECT_PROOFS) | set(g._BROWSER_NPM_PROOFS)

    workers_one_found: set[str] = set()
    for suite_id, args in g._BROWSER_DIRECT_PROOFS.items():
        if _command_uses_workers_one(args):
            workers_one_found.add(suite_id)
    for suite_id, (script_name, expected_cmd) in g._BROWSER_NPM_PROOFS.items():
        pkg_cmd = package_scripts.get(script_name, "")
        if _command_uses_workers_one(expected_cmd) or _command_uses_workers_one(pkg_cmd):
            workers_one_found.add(suite_id)

    unexpected_workers_one = sorted(workers_one_found - set(_PLAYWRIGHT_WORKERS_ONE_ALLOWLIST))
    assert not unexpected_workers_one, (
        "New Playwright proof(s) registered with --workers=1 without an allowlist entry: "
        f"{unexpected_workers_one}. Use --workers=2+ with configureFastParallelProof(test) "
        "from web/e2e/helpers/fast-proof.mjs or document an explicit exception."
    )
    for suite_id, reason in _PLAYWRIGHT_WORKERS_ONE_ALLOWLIST.items():
        assert suite_id in all_proofs, f"stale _PLAYWRIGHT_WORKERS_ONE_ALLOWLIST entry: {suite_id}"
        assert reason.strip(), f"empty allowlist reason for {suite_id}"
        assert suite_id in workers_one_found, (
            f"{suite_id} no longer uses --workers=1; remove it from _PLAYWRIGHT_WORKERS_ONE_ALLOWLIST"
        )

    proof_preview_src = (REPO / "web/scripts/proof-preview.mjs").read_text(encoding="utf-8")
    dev_server_suites = _parse_dev_server_suites(proof_preview_src)
    unexpected_dev = sorted(set(dev_server_suites) - set(_DEV_SERVER_SUITES_ALLOWLIST))
    assert not unexpected_dev, (
        "Suite(s) added to DEV_SERVER_SUITES in web/scripts/proof-preview.mjs without an "
        f"allowlist entry: {unexpected_dev}. Keep proofs on the shared production preview export."
    )
    for suite_id, reason in _DEV_SERVER_SUITES_ALLOWLIST.items():
        assert reason.strip(), f"empty _DEV_SERVER_SUITES_ALLOWLIST reason for {suite_id}"
        assert suite_id in dev_server_suites, f"stale _DEV_SERVER_SUITES_ALLOWLIST entry: {suite_id}"


def test_playwright_guard_parsers_catch_regressions():
    assert _command_uses_workers_one(["playwright.config.mjs", "e2e/a.spec.mjs", "--workers=1"])
    assert _command_uses_workers_one(["playwright.config.mjs", "--workers", "1"])
    assert not _command_uses_workers_one(["playwright.config.mjs", "--workers=2"])
    assert _command_uses_workers_one("playwright test e2e/a.spec.mjs --workers=1")
    assert _command_uses_workers_one("playwright test e2e/a.spec.mjs --workers 1")
    assert not _command_uses_workers_one("playwright test e2e/a.spec.mjs --workers=2")
    assert _parse_dev_server_suites("export const DEV_SERVER_SUITES = Object.freeze([])") == []
    assert _parse_dev_server_suites(
        "export const DEV_SERVER_SUITES = Object.freeze(['web-slow-dev-proof'])"
    ) == ["web-slow-dev-proof"]


def test_hygiene_check_registered_as_fast_early_feedback_gate():
    g = _load_runner()
    suites = g.build_suites()
    rows = [s for s in suites if s.id == "test-hygiene-check"]
    assert len(rows) == 1
    row = rows[0]
    assert row.kind == "script"
    assert row.cwd == g.SCRIPTS_DIR
    assert row.argv[1:] == ["ci/test_hygiene_check.py"]
    assert row.id in g._EARLY_FEEDBACK_SUITES
    assert not g.lane_resources(row)
    unit_rows = [s for s in suites if s.id == "scripts-ci-test-hygiene"]
    assert len(unit_rows) == 1
    assert unit_rows[0].kind == "pytest"
    assert "ci/tests/test_hygiene_check.py" in unit_rows[0].argv
    selection = json.loads((SCRIPTS / "ci/test-selection-map.json").read_text(encoding="utf-8"))
    assert selection["mandatory_suite_ids"].count("test-hygiene-check") == 1
    assert selection["mandatory_suite_ids"].count("scripts-ci-test-hygiene") == 1
