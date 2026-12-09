"""Wave 6 shard setup plan: PostgreSQL and Chromium skip only when no planned suite can use them."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
CI_PATH = ROOT / ".codebuild/ci.sh"
BASH = shutil.which("bash")


def _load_runner():
    spec = importlib.util.spec_from_file_location("run_all_gates_setup_plan", ROOT / "scripts/run-all-gates.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


g = _load_runner()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """An isolated repository root for the lexical scans (cache reset per test)."""
    monkeypatch.setattr(g, "REPO", tmp_path)
    monkeypatch.setattr(g, "_setup_scan_cache", {})
    return tmp_path


def _write(root: Path, rel: str, text: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _pytest(root, suite_id, *targets, **extra):
    return g.Suite(suite_id, suite_id, "pytest", root / "server",
                   [sys.executable, "-m", "pytest", *targets, "-q"], 1, **extra)


def test_postgres_need_is_exactly_the_gate_database_flags(repo):
    plain = _pytest(repo, "server-plain", "tests/test_a.py")
    assert not g.suite_needs_postgres(plain)
    assert g.suite_needs_postgres(_pytest(repo, "server-db", "tests/test_a.py", db_gated=True))
    assert g.suite_needs_postgres(_pytest(repo, "server-uses", "tests/test_a.py", uses_database=True))
    deferred = _pytest(repo, "server-deferred", "tests/test_a.py", db_gated=True, db_deferred="follow-up")
    assert g.suite_needs_postgres(deferred)  # conservative: a deferred proof still plans PostgreSQL


@pytest.mark.parametrize("suite_id,kind,argv", [
    ("web-anything", "script", ["npm", "run", "x"]),
    ("harness-audit-high", "npm-audit", ["npm", "audit"]),
    ("server-browser-flow", "pytest", ["python", "-m", "pytest", "tests/test_a.py"]),
    ("web-x", "vitest", ["npx", "playwright", "test"]),
    ("web-walk-unit", "vitest", ["npx", "vitest", "run"]),
    ("web-demo-gate-like", "pytest", ["python", "-m", "pytest", "tests/test_a.py"]),
])
def test_scripts_wrappers_and_named_browser_surfaces_need_chromium(repo, suite_id, kind, argv):
    _write(repo, "server/tests/test_a.py", "def test_a():\n    pass\n")
    assert g.suite_needs_browser(g.Suite(suite_id, suite_id, kind, repo / "server", argv, 1))


def test_type_checks_never_need_chromium(repo):
    assert not g.suite_needs_browser(g.Suite("harness-tsc", "tsc", "tsc", repo, ["npx", "tsc", "--noEmit"], None))


def test_pytest_browser_need_follows_resolved_imports_to_a_launcher(repo):
    _write(repo, "server/producer.py", "def go():\n    from playwright.sync_api import sync_playwright\n")
    _write(repo, "server/service.py", "from producer import go\n")
    _write(repo, "server/app.py", "import service\n")
    _write(repo, "server/other/service.py", "VALUE = 1\n")      # same stem, different package
    _write(repo, "server/tests/test_app.py", "import app\n")
    _write(repo, "server/tests/test_plain.py", "from other import service\n")
    _write(repo, "server/tests/test_runs_script.py", "SCRIPT = 'producer.py'\n")
    assert g.suite_needs_browser(_pytest(repo, "server-app", "tests/test_app.py"))
    assert g.suite_needs_browser(_pytest(repo, "server-script", "tests/test_runs_script.py"))
    assert not g.suite_needs_browser(_pytest(repo, "server-plain", "tests/test_plain.py"))
    # A directory target covers every file under it; a conftest above a target counts too.
    assert g.suite_needs_browser(_pytest(repo, "server-dir", "tests"))
    _write(repo, "server/tests/conftest.py", "import app\n")
    g._setup_scan_cache.clear()
    assert g.suite_needs_browser(_pytest(repo, "server-plain-2", "tests/test_plain.py"))


@pytest.mark.parametrize("argv", [
    [sys.executable, "-m", "pytest", "-q"],                      # no file target: unprovable
    [sys.executable, "-m", "pytest", "tests/test_missing.py"],   # missing target: unprovable
])
def test_pytest_without_provable_targets_needs_chromium(repo, argv):
    _write(repo, "server/tests/test_a.py", "def test_a():\n    pass\n")
    assert g.suite_needs_browser(g.Suite("server-x", "x", "pytest", repo / "server", argv, 1))


def test_pytest_config_naming_playwright_needs_chromium(repo):
    _write(repo, "server/tests/test_a.py", "def test_a():\n    pass\n")
    assert not g.suite_needs_browser(_pytest(repo, "server-a", "tests/test_a.py"))
    _write(repo, "server/pytest.ini", "[pytest]\naddopts = -p playwright\n")
    g._setup_scan_cache.clear()
    assert g.suite_needs_browser(_pytest(repo, "server-a", "tests/test_a.py"))


@pytest.mark.parametrize("text,needs", [
    ("import { render } from '@testing-library/react'", False),
    ("// jsdom does not emulate Chromium focus", False),
    ("import { chromium } from 'playwright'", True),
    ("import { test } from '@playwright/test'", True),
    ("const b = await chromium.launch()", True),
    ("spawnSync('npx', ['playwright', 'test'])", True),
])
def test_vitest_browser_need_scans_its_spec_tree(repo, text, needs):
    _write(repo, "web/src/a.test.js", text)
    suite = g.Suite("web-vitest-0", "web vitest", "vitest", repo / "web", ["npx", "vitest", "run"], 1)
    assert g.suite_needs_browser(suite) is needs


def test_unbounded_scan_fails_closed(repo, monkeypatch):
    _write(repo, "server/tests/test_a.py", "def test_a():\n    pass\n")
    monkeypatch.setattr(g, "_SCAN_MAX_FILES", 0)
    assert g.suite_needs_browser(_pytest(repo, "server-a", "tests/test_a.py"))


def test_shard_browser_decision_short_circuits_and_fails_closed(repo, monkeypatch):
    script = g.Suite("web-x", "x", "script", repo, ["npm", "run", "x"], None)
    tsc = g.Suite("harness-tsc", "tsc", "tsc", repo, ["npx", "tsc"], None)
    monkeypatch.setattr(g, "playwright_python_closure", lambda: pytest.fail("cheap checks decide first"))
    assert g.shard_browser_suite([tsc, script]) == "web-x"
    assert g.shard_browser_suite([tsc]) is None

    def boom(_suite):
        raise RuntimeError("scan crashed")
    monkeypatch.setattr(g, "suite_needs_browser", boom)
    pytest_suite = _pytest(repo, "server-a", "tests/test_a.py")
    assert g.shard_browser_suite([pytest_suite]) == "error"
    assert g.shard_needs_browser([pytest_suite])


def test_plan_needs_document(repo):
    _write(repo, "server/tests/test_a.py", "def test_a():\n    pass\n")
    plain = _pytest(repo, "server-a", "tests/test_a.py")
    db = _pytest(repo, "server-db", "tests/test_a.py", uses_database=True)
    plan = g.plan_needs([plain, db])
    assert plan == {"schema": "leaf.ci.plan-needs.v1", "suite_count": 2,
                    "suite_ids": ["server-a", "server-db"], "browser": False,
                    "browser_first_suite": None, "postgres": True, "postgres_suites": ["server-db"]}
    assert g.plan_needs([plain])["postgres"] is False


def test_before_heavy_command_receives_the_browser_decision(tmp_path, monkeypatch):
    suites = [g.Suite("server-a", "a", "pytest", tmp_path, ["fixture"], None)]
    monkeypatch.setattr(g, "run_suite_guarded", lambda suite, *a, **k: g.Result(suite, "PASS", "-", 0.01))
    monkeypatch.setattr(g, "record_attempt", lambda *_args: None)
    seen = []

    def prerequisites(command, **kwargs):
        seen.append(kwargs["env"].get("LEAF_CI_BROWSER_REQUIRED"))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(g.subprocess, "run", prerequisites)
    for required, expected in ((False, "0"), (True, "1")):
        g.run_suites_parallel(suites, tmp_path, 1, 0, True, early_feedback=True,
                              before_heavy_command=["ci.sh", "--heavy-prerequisites"],
                              browser_required=required)
        assert seen[-1] == expected
    g.run_suites_parallel(suites, tmp_path, 1, 0, True, early_feedback=True,
                          before_heavy_command=["ci.sh", "--heavy-prerequisites"])
    assert seen[-1] == "1"   # the default installs the browser
    monkeypatch.setenv("LEAF_CI_BROWSER_REQUIRED", "0")
    assert "LEAF_CI_BROWSER_REQUIRED" not in g.clean_env()


def _cli(*args):
    env = {k: v for k, v in os.environ.items() if k not in ("LEAF_CHANGED_PATHS", "PYTHONSAFEPATH")}
    return subprocess.run([sys.executable, str(ROOT / "scripts/run-all-gates.py"), *args],
                          cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)


def test_plan_needs_cli_prints_one_document_and_runs_nothing():
    result = _cli("--plan-needs", "--only", "harness-tsc-noemit")
    assert result.returncode == 0, result.stderr
    plan = json.loads(result.stdout.strip().splitlines()[-1])
    assert plan["schema"] == "leaf.ci.plan-needs.v1"
    assert plan["suite_ids"] == ["harness-tsc-noemit"] and plan["postgres"] is False
    assert "GATE_RESULT" not in result.stdout
    refused = _cli("--plan-needs", "--list")
    assert refused.returncode == 2


# --- ci.sh -------------------------------------------------------------------

def _section(script: str, begin: str, end: str) -> str:
    start = script.index(begin)
    return script[start:script.index(end, start) + len(end)]


def _run_plan(plan_line, env_overrides, plan_status=0):
    """Execute the real plan block and PostgreSQL block with an inert runner and database."""
    script = CI_PATH.read_text(encoding="utf-8")
    plan_block = _section(script, "# LEAF_SETUP_PLAN_BEGIN", "# LEAF_SETUP_PLAN_END")
    pg_block = _section(script, 'echo "LEAF_T start postgres ', 'export LEAF_GATE_DATABASE_URL')
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        calls = directory / "calls"
        command = '''set -euo pipefail
CODEBUILD_SRC_DIR="$TEST_DIR"
pr_tier_active="$TEST_TIER"
only_args=()
python() {
  if [[ "$1" == scripts/run-all-gates.py ]]; then
    printf '%s\\n' "$*" >> "$TEST_CALLS"
    printf 'noise\\n%s\\n' "$TEST_PLAN"
    return "$TEST_PLAN_STATUS"
  fi
  command "$TEST_PYTHON" "$@"
}
timeout() { while [[ "$1" == --* ]]; do shift; done; shift; "$@"; }
bash() {
  printf 'PG %s\\n' "$2" >> "$TEST_CALLS"
  [[ "$2" == start ]] && printf 'postgresql://inert\\n'
  return 0
}
''' + plan_block + "\n" + pg_block + '''
printf 'URL=%s\\n' "$LEAF_GATE_DATABASE_URL"
'''
        env = {k: v for k, v in os.environ.items()
               if k not in ("LEAF_CI_FULL", "LEAF_CI_ALWAYS_SETUP", "LEAF_DIAGNOSTIC_PROFILE",
                            "CODEBUILD_WEBHOOK_EVENT", "BASH_ENV")}
        env.update(TEST_DIR=directory.as_posix(), TEST_CALLS=calls.as_posix(), TEST_PLAN=plan_line,
                   TEST_PLAN_STATUS=str(plan_status), TEST_PYTHON=sys.executable,
                   TEST_TIER=env_overrides.pop("TEST_TIER", "0"), MSYS_NO_PATHCONV="1")
        env.update(env_overrides)
        result = subprocess.run([BASH, "-c", command], env=env, capture_output=True, text=True, timeout=120)
        return result, calls.read_text(encoding="utf-8") if calls.exists() else ""


def _plan(postgres, suites=("web-vitest-0",)):
    return json.dumps({"schema": "leaf.ci.plan-needs.v1", "suite_count": len(suites),
                       "suite_ids": list(suites), "browser": False, "browser_first_suite": None,
                       "postgres": postgres, "postgres_suites": ["server-db"] if postgres else []})


PR = {"CODEBUILD_WEBHOOK_EVENT": "PULL_REQUEST_UPDATED"}


@pytest.mark.skipif(not BASH, reason="bash is not on PATH")
def test_ci_skips_postgres_only_for_a_valid_db_free_pr_plan():
    result, calls = _run_plan(_plan(False), dict(PR, TEST_TIER="1"))
    assert result.returncode == 0, result.stderr
    assert "postgres: skipped (0 db suites on this shard)" in result.stdout
    assert "PG start" not in calls and "URL=\n" in result.stdout
    assert "--plan-needs --tier-file scripts/ci/pr-tier.json" in calls
    started, calls = _run_plan(_plan(True), dict(PR))
    assert "PG start" in calls and "URL=postgresql://inert" in started.stdout


@pytest.mark.skipif(not BASH, reason="bash is not on PATH")
@pytest.mark.parametrize("plan_line,status,overrides", [
    (_plan(False), 0, {"LEAF_CI_FULL": "1"}),
    (_plan(False), 0, {"LEAF_CI_ALWAYS_SETUP": "1"}),
    (_plan(False), 0, {"LEAF_DIAGNOSTIC_PROFILE": "web-demo-suite"}),
    (_plan(False), 0, {"CODEBUILD_WEBHOOK_EVENT": "PUSH"}),
    (_plan(False), 0, {"CODEBUILD_WEBHOOK_EVENT": ""}),
    (_plan(False), 3, {}),                                   # runner refused
    ("", 0, {}),                                             # empty output
    ("not json", 0, {}),
    (json.dumps({"schema": "other", "suite_ids": ["a"], "suite_count": 1,
                 "postgres": False, "postgres_suites": []}), 0, {}),
    (_plan(False, suites=()), 0, {}),                        # no suites
    (json.dumps({"schema": "leaf.ci.plan-needs.v1", "suite_ids": ["a"], "suite_count": 1,
                 "postgres": False, "postgres_suites": ["server-db"]}), 0, {}),   # inconsistent
    (json.dumps({"schema": "leaf.ci.plan-needs.v1", "suite_ids": ["a"], "suite_count": 1,
                 "postgres": 0, "postgres_suites": []}), 0, {}),                  # not a bool
])
def test_ci_starts_postgres_on_every_forced_or_unreadable_plan(plan_line, status, overrides):
    result, calls = _run_plan(plan_line, dict(PR, **overrides), plan_status=status)
    assert result.returncode == 0, result.stderr
    assert "PG start" in calls, result.stdout + result.stderr
    assert "postgres: skipped" not in result.stdout


def _heavy(env_overrides):
    script = CI_PATH.read_text(encoding="utf-8")
    assert 'LEAF_CI_BROWSER_REQUIRED:-1}" == 0' in script
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        (directory / "web").mkdir()
        stub_dir = directory / "bin"
        stub_dir.mkdir()
        calls = directory / "calls"
        for name in ("npx", "npm", "python"):
            stub = stub_dir / name
            stub.write_text('#!/usr/bin/env bash\nprintf "%s %s\\n" "${0##*/}" "$*" >> "$TEST_CALLS"\nexit 0\n',
                            encoding="utf-8")
            stub.chmod(0o755)
        env = {k: v for k, v in os.environ.items()
               if k not in ("CI_SHARD_TOTAL", "CI_SHARD_INDEX", "BASH_ENV", "LEAF_CI_WEB_FAMILY_REQUIRED",
                            "LEAF_CI_POSTGRES_SETUP_STATUS", "LEAF_CI_CACHE_DIR", "LEAF_DEP_CACHE_HELPER",
                            "LEAF_CI_BROWSER_REQUIRED", "LEAF_CI_FULL", "LEAF_CI_ALWAYS_SETUP",
                            "CODEBUILD_WEBHOOK_EVENT")}
        env.update(CODEBUILD_SRC_DIR=directory.as_posix(), TEST_CALLS=calls.as_posix(),
                   PATH=str(stub_dir) + os.pathsep + env.get("PATH", ""),
                   MSYS_NO_PATHCONV="1", MSYS2_ARG_CONV_EXCL="*", **env_overrides)
        result = subprocess.run([BASH, CI_PATH.as_posix(), "--heavy-prerequisites"],
                                env=env, capture_output=True, text=True, timeout=60)
        return result, calls.read_text(encoding="utf-8") if calls.exists() else ""


@pytest.mark.skipif(not BASH, reason="bash is not on PATH")
def test_heavy_prerequisites_skip_chromium_only_when_the_runner_says_so_on_a_pr():
    result, calls = _heavy(dict(PR, LEAF_CI_BROWSER_REQUIRED="0"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "chromium: skipped (0 browser suites on this shard)" in result.stdout
    assert "playwright install" not in calls and "pdf about:blank" not in calls
    assert "run build" in calls          # the web bundle and license fence still run
    for overrides in ({"LEAF_CI_BROWSER_REQUIRED": "1"}, {}, {"LEAF_CI_FULL": "1"},
                      {"LEAF_CI_ALWAYS_SETUP": "1"}, {"CODEBUILD_WEBHOOK_EVENT": "PUSH"}):
        env = dict(PR, LEAF_CI_BROWSER_REQUIRED="0")
        env.update(overrides)
        if not overrides:
            env.pop("LEAF_CI_BROWSER_REQUIRED")
        result, calls = _heavy(env)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "playwright install" in calls, overrides
        assert "chromium: skipped" not in result.stdout
