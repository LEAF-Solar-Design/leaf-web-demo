"""Unit tests for Wave 10B static test-hygiene gate, PG truncate helpers, and budget hook."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_module_from_path(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


hygiene = _load_module_from_path(
    "leaf_ci_test_hygiene_check",
    REPO_ROOT / "scripts" / "ci" / "test_hygiene_check.py",
)

# Module-level fixture sources (outside per-test functions so this test file
# itself passes every test-hygiene rule cleanly with zero allowlist exemptions).
_BAD_PER_TEST_SCHEMA_SRC = """
import pytest

@pytest.fixture
def per_test_db(conn, db):
    conn.execute("CREATE SCHEMA temp_per_test")
    db.reset_pool()
    yield
    conn.execute("DROP SCHEMA temp_per_test CASCADE")

def test_does_bad_ddl(conn, db):
    db.reset_pool()
    conn.execute("CREATE SCHEMA bad_inline")
"""

_GOOD_MODULE_SCOPED_SCHEMA_SRC = """
import pytest

@pytest.fixture(scope="module")
def shared_schema(conn, db):
    conn.execute("CREATE SCHEMA shared_mod_schema")
    db.reset_pool()
    yield
    conn.execute("DROP SCHEMA shared_mod_schema CASCADE")

@pytest.fixture(scope="session")
def session_schema(conn):
    conn.execute("CREATE SCHEMA shared_session_schema")
    yield
    conn.execute("DROP SCHEMA shared_session_schema CASCADE")

def _module_helper(conn):
    conn.execute("CREATE SCHEMA helper_schema")

def test_with_docstring_only():
    \"\"\"Uses shared_schema instead of per-test CREATE SCHEMA / DROP SCHEMA.\"\"\"
    assert True
"""

_ALLOWED_PER_TEST_SCHEMA_SRC = """
def test_intentional_pool_reset(conn, db):
    db.reset_pool()  # perf-allow: testing pool recovery behavior
    # perf-allow: testing schema migration failure rollback
    conn.execute("CREATE SCHEMA rollback_probe")
"""


# --------------------------------------------------------------------------- #
# 1. Python test time.sleep rule
# --------------------------------------------------------------------------- #
def test_flags_sleep_above_threshold_and_allows_small_or_non_test():
    src = "\n".join([
        "import time",
        "from time import sleep as snooze",
        "def test_sleeps():",
        "    time.sleep(0.05)",
        "    time.sleep(0.1)",
        "    time.sleep(0.11)",
        "    time.sleep(1)",
        "    snooze(0.5)",
    ])
    viols = hygiene.check_file_content("server/tests/test_sample.py", src)
    assert [(v.lineno, v.rule) for v in viols] == [
        (6, "py-test-sleep"),
        (7, "py-test-sleep"),
        (8, "py-test-sleep"),
    ]
    # *_test.py naming is checked too
    viols_alt = hygiene.check_file_content("server/tests/sample_test.py", src)
    assert len(viols_alt) == 3
    # Non-test Python file is NOT flagged for time.sleep
    assert hygiene.check_file_content("server/worker.py", src) == []


def test_perf_allow_inline_and_line_above_requires_reason():
    src = "\n".join([
        "import time",
        "def test_allows():",
        "    time.sleep(0.5)  # perf-allow: verifying TTL expiry",
        "    # perf-allow: wall-clock debounce window",
        "    time.sleep(0.5)",
        "    time.sleep(0.5)  # perf-allow:",
    ])
    viols = hygiene.check_file_content("server/tests/test_allow.py", src)
    assert [(v.lineno, v.rule) for v in viols] == [(6, "py-test-sleep")]


# --------------------------------------------------------------------------- #
# 2. Per-test db.reset_pool() and CREATE/DROP SCHEMA rule
# --------------------------------------------------------------------------- #
def test_flags_per_test_reset_pool_and_schema_ddl():
    viols = hygiene.check_file_content("server/tests/test_pg_bad.py", _BAD_PER_TEST_SCHEMA_SRC)
    rules = [(v.lineno, v.rule) for v in viols]
    assert len(rules) == 5
    assert [r for _, r in rules] == [
        "py-test-schema-ddl",
        "py-test-reset-pool",
        "py-test-schema-ddl",
        "py-test-reset-pool",
        "py-test-schema-ddl",
    ]


def test_allows_module_session_fixtures_conftest_and_perf_allow():
    assert hygiene.check_file_content(
        "server/tests/test_pg_good.py", _GOOD_MODULE_SCOPED_SCHEMA_SRC
    ) == []
    # conftest.py is excluded from test_*.py per-test rules
    assert hygiene.check_file_content(
        "server/tests/conftest.py", _BAD_PER_TEST_SCHEMA_SRC
    ) == []
    assert hygiene.check_file_content(
        "server/tests/test_pg_allowed.py", _ALLOWED_PER_TEST_SCHEMA_SRC
    ) == []


# --------------------------------------------------------------------------- #
# 3. rglob("*.py") rule + explicit allowlist
# --------------------------------------------------------------------------- #
def test_rglob_py_flagged_in_feature_tests_and_exempt_in_allowlisted_contracts():
    src = "\n".join([
        "from pathlib import Path",
        "def test_scan():",
        '    a = list(Path(".").rglob("*.py"))',
        '    b = list(Path(".").rglob("**/*.py"))',
        '    c = list(Path(".").rglob("*.json"))',
        '    d = list(Path(".").rglob("*.py"))  # perf-allow: explicit test scan',
    ])
    viols = hygiene.check_file_content("server/tests/test_feature.py", src)
    assert [(v.lineno, v.rule) for v in viols] == [
        (3, "py-test-rglob-py"),
        (4, "py-test-rglob-py"),
    ]
    # Explicit contract allowlist stays clean
    assert hygiene.check_file_content("server/tests/test_no_da_imports_static.py", src) == []
    assert hygiene.check_file_content("scripts/test_gate_runner.py", src) == []


# --------------------------------------------------------------------------- #
# 4. Playwright waitForTimeout(> 300) rule
# --------------------------------------------------------------------------- #
def test_playwright_wait_for_timeout_rule():
    src = "\n".join([
        "test('demo', async ({ page }) => {",
        "  await page.waitForTimeout(100)",
        "  await page.waitForTimeout(300)",
        "  await page.waitForTimeout(301)",
        "  await page.waitForTimeout(2_600)",
        "  await page.waitForTimeout(scaled(500))",
        "  await page.waitForTimeout(2 * 1000)",
        "  // await page.waitForTimeout(9000)",
        "  /* await page.waitForTimeout(9000) */",
        "  await page.waitForTimeout(1500) // perf-allow: CSS transition settle",
        "  // perf-allow: debounce verification",
        "  await page.waitForTimeout(1500)",
        "})",
    ])
    viols = hygiene.check_file_content("web/e2e/sample.spec.mjs", src)
    assert [(v.lineno, v.rule) for v in viols] == [
        (4, "pw-wait-for-timeout"),
        (5, "pw-wait-for-timeout"),
        (6, "pw-wait-for-timeout"),
        (7, "pw-wait-for-timeout"),
    ]
    # Non-spec files under web/e2e/ are not flagged
    assert hygiene.check_file_content("web/e2e/helpers/util.mjs", src) == []


# --------------------------------------------------------------------------- #
# 5. Any Python file .read(>= 16 MiB) rule
# --------------------------------------------------------------------------- #
def test_large_read_flagged_for_literals_expressions_and_constants():
    src = "\n".join([
        "LIMIT = 32 * 1024 * 1024",
        "def load(stream):",
        "    a = stream.read()",
        "    b = stream.read(1024 * 1024)",
        "    c = stream.read(16 * 1024 * 1024 - 1)",
        "    d = stream.read(16777216)",
        "    e = stream.read(16 * 1024 * 1024)",
        "    f = stream.read(16 << 20)",
        "    g = stream.read(LIMIT + 1)",
        "    h = stream.read(32 * 1024 * 1024)  # perf-allow: bounded streaming test",
    ])
    viols = hygiene.check_file_content("server/upload_parser.py", src)
    assert [(v.lineno, v.rule) for v in viols] == [
        (6, "py-large-read"),
        (7, "py-large-read"),
        (8, "py-large-read"),
        (9, "py-large-read"),
    ]


# --------------------------------------------------------------------------- #
# 6. Diff-only enforcement, --files mode, JSON output, and kill switch
# --------------------------------------------------------------------------- #
def test_diff_mode_checks_only_added_lines_and_honors_kill_switch(tmp_path, monkeypatch, capsys):
    def git(*args: str) -> None:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.returncode == 0

    git("init")
    git("config", "user.email", "ci@example.com")
    git("config", "user.name", "CI")

    test_file = tmp_path / "server" / "tests" / "test_legacy.py"
    test_file.parent.mkdir(parents=True)
    # Legacy violation committed on base branch
    test_file.write_text("import time\ndef test_old():\n    time.sleep(2.0)\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(tmp_path), capture_output=True, text=True, check=True
    ).stdout.strip()

    # Add a clean test -> MUST PASS even though line 3 has a legacy sleep
    test_file.write_text(
        "import time\ndef test_old():\n    time.sleep(2.0)\n\ndef test_new_clean():\n    assert 1 == 1\n",
        encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-m", "clean addition")
    monkeypatch.delenv("LEAF_TEST_HYGIENE_OFF", raising=False)
    assert hygiene.main(["--repo-root", str(tmp_path), "--base", base_sha]) == 0
    capsys.readouterr()

    # Add a new violating line -> MUST FAIL reporting ONLY the newly added line (line 7)
    test_file.write_text(
        "import time\ndef test_old():\n    time.sleep(2.0)\n\n"
        "def test_new_clean():\n    assert 1 == 1\n    time.sleep(0.5)\n",
        encoding="utf-8",
    )
    rc = hygiene.main(["--repo-root", str(tmp_path), "--base", base_sha, "--json"])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "fail"
    assert [(v["path"], v["lineno"], v["rule"]) for v in payload["violations"]] == [
        ("server/tests/test_legacy.py", 7, "py-test-sleep")
    ]

    # Kill switch bypasses cleanly
    monkeypatch.setenv("LEAF_TEST_HYGIENE_OFF", "1")
    assert hygiene.main(["--repo-root", str(tmp_path), "--base", base_sha]) == 0


def test_files_mode_and_non_git_graceful_noop(tmp_path, monkeypatch):
    monkeypatch.delenv("LEAF_TEST_HYGIENE_OFF", raising=False)
    # Non-git directory -> graceful exit 0
    assert hygiene.main(["--repo-root", str(tmp_path)]) == 0

    # --files mode checks every line directly without git
    bad_spec = tmp_path / "web" / "e2e" / "bad.spec.mjs"
    bad_spec.parent.mkdir(parents=True)
    bad_spec.write_text("await page.waitForTimeout(750)\n", encoding="utf-8")
    assert hygiene.main(["--repo-root", str(tmp_path), "--files", str(bad_spec)]) == 1


# --------------------------------------------------------------------------- #
# 7. Canonical PG TRUNCATE helpers + slow_budget / LEAF_TEST_BUDGET_S hook
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "conftest_rel",
    ["server/tests/conftest.py", "platform/tests/conftest.py"],
)
def test_conftest_pg_truncate_helpers_preserve_seeded_tables(conftest_rel):
    mod = _load_module_from_path(
        f"conftest_under_test_{conftest_rel.replace('/', '_')}",
        REPO_ROOT / conftest_rel,
    )
    dsn = mod.pg_schema_url("postgresql://u:p@localhost:5432/db?sslmode=disable", "leaf_test_abc")
    assert "sslmode=disable" in dsn
    assert "options=-csearch_path%3Dleaf_test_abc" in dsn

    executed: list[str] = []
    committed = []

    class FakeCursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            return self._rows[0] if self._rows else None

    class FakeConn:
        autocommit = False

        def execute(self, sql_text, params=None):
            executed.append(sql_text)
            if "pg_tables" in sql_text:
                return FakeCursor([
                    {"tablename": "audit_events"},
                    {"tablename": "fleet_seed_state"},
                    {"tablename": "orgs"},
                ])
            if '"fleet_seed_state"' in sql_text:
                return FakeCursor([(1,)])
            return FakeCursor([])

        def commit(self):
            committed.append(True)

    conn = FakeConn()
    tables = mod.discover_truncatable_tables(conn, "leaf_test_abc")
    assert tables == ("audit_events", "orgs")

    count = mod.truncate_schema_tables(conn, "leaf_test_abc", tables)
    assert count == 2
    assert committed == [True]
    assert executed[-1] == (
        'TRUNCATE "leaf_test_abc"."audit_events", "leaf_test_abc"."orgs" '
        "RESTART IDENTITY CASCADE"
    )
    assert mod.truncate_schema_tables(conn, "leaf_test_abc", ()) == 0


@pytest.mark.parametrize(
    "conftest_rel",
    ["server/tests/conftest.py", "platform/tests/conftest.py"],
)
def test_conftest_budget_helpers_unit(conftest_rel):
    mod = _load_module_from_path(
        f"conftest_budget_{conftest_rel.replace('/', '_')}",
        REPO_ROOT / conftest_rel,
    )
    assert mod.parse_test_budget_seconds({}) is None
    assert mod.parse_test_budget_seconds({"LEAF_TEST_BUDGET_S": "0"}) is None
    assert mod.parse_test_budget_seconds({"LEAF_TEST_BUDGET_S": "-1"}) is None
    assert mod.parse_test_budget_seconds({"LEAF_TEST_BUDGET_S": "bad"}) is None
    assert mod.parse_test_budget_seconds({"LEAF_TEST_BUDGET_S": "1.5"}) == 1.5

    assert mod.item_in_budget_scope("server/tests/test_a.py", {}) is True
    assert mod.item_in_budget_scope(
        "/repo/server/tests/test_a.py",
        {"LEAF_TEST_BUDGET_FILES": "server/tests/test_a.py,server/tests/test_b.py"},
    ) is True
    assert mod.item_in_budget_scope(
        "/repo/server/tests/test_c.py",
        {"LEAF_TEST_BUDGET_FILES": "server/tests/test_a.py"},
    ) is False

    unmarked = SimpleNamespace(get_closest_marker=lambda _name: None)
    assert mod.effective_test_budget_s(unmarked, 2.0) == 2.0

    exempt = SimpleNamespace(
        get_closest_marker=lambda _name: SimpleNamespace(args=(), kwargs={"reason": "heavy"})
    )
    assert mod.effective_test_budget_s(exempt, 2.0) is None

    capped = SimpleNamespace(
        get_closest_marker=lambda _name: SimpleNamespace(args=(), kwargs={"seconds": 5.0})
    )
    assert mod.effective_test_budget_s(capped, 2.0) == 5.0


def test_slow_budget_hook_enforces_opt_in_budget_via_pytest(tmp_path):
    """End-to-end pytest proof that LEAF_TEST_BUDGET_S is off by default and enforced when enabled."""
    conftest_dst = tmp_path / "conftest.py"
    conftest_dst.write_text(
        (REPO_ROOT / "server" / "tests" / "conftest.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    sample = tmp_path / "test_budget_probe.py"
    sample.write_text(
        "\n".join([
            "import time",
            "import pytest",
            "",
            "def test_unmarked_slow():",
            "    time.sleep(0.06)",
            "",
            '@pytest.mark.slow_budget(reason="intentional slow test")',
            "def test_marked_exempt():",
            "    time.sleep(0.06)",
            "",
            '@pytest.mark.slow_budget(seconds=2.0, reason="custom cap")',
            "def test_marked_custom_cap():",
            "    time.sleep(0.06)",
        ]),
        encoding="utf-8",
    )

    base_env = {k: v for k, v in os.environ.items() if not k.startswith("LEAF_TEST_BUDGET")}
    cmd = [
        sys.executable, "-m", "pytest", "-p", "no:xonsh", "-p", "no:cov",
        "-p", "no:cacheprovider", "--strict-markers", "-q", str(sample),
    ]

    # Default off: all 3 tests pass
    off_proc = subprocess.run(cmd, cwd=str(tmp_path), env=base_env, capture_output=True, text=True, timeout=30)
    assert off_proc.returncode == 0, off_proc.stdout + off_proc.stderr

    # Opt-in budget = 0.02s: unmarked fails, both @pytest.mark.slow_budget tests pass
    on_env = {**base_env, "LEAF_TEST_BUDGET_S": "0.02"}
    on_proc = subprocess.run(cmd, cwd=str(tmp_path), env=on_env, capture_output=True, text=True, timeout=30)
    assert on_proc.returncode == 1, on_proc.stdout + on_proc.stderr
    assert "test_unmarked_slow" in on_proc.stdout
    assert "exceeded LEAF_TEST_BUDGET_S" in on_proc.stdout
    assert "1 failed, 2 passed" in on_proc.stdout

    # PR-diff file filter excludes non-matching files cleanly
    scoped_env = {**on_env, "LEAF_TEST_BUDGET_FILES": "server/tests/test_other.py"}
    scoped_proc = subprocess.run(cmd, cwd=str(tmp_path), env=scoped_env, capture_output=True, text=True, timeout=30)
    assert scoped_proc.returncode == 0, scoped_proc.stdout + scoped_proc.stderr


# --------------------------------------------------------------------------- #
# 8. Canonical web/e2e/helpers/fast-proof.mjs export smoke check
# --------------------------------------------------------------------------- #
def test_fast_proof_mjs_helper_exports_expected_config():
    helper_path = REPO_ROOT / "web" / "e2e" / "helpers" / "fast-proof.mjs"
    assert helper_path.is_file()
    node = shutil.which("node")
    if not node:
        return
    script = (
        f"import {{ FAST_PROOF_USE, configureFastParallelProof }} from {helper_path.as_uri()!r}; "
        "const calls = []; "
        "const fakeTest = { use: (c) => calls.push(['use', c]), "
        "describe: { configure: (c) => calls.push(['configure', c]) } }; "
        "configureFastParallelProof(fakeTest); "
        "console.log(JSON.stringify({ FAST_PROOF_USE, calls }));"
    )
    proc = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["FAST_PROOF_USE"] == {"trace": "off", "video": "off", "reducedMotion": "reduce"}
    assert data["calls"] == [
        ["use", {"trace": "off", "video": "off", "reducedMotion": "reduce"}],
        ["configure", {"mode": "parallel"}],
    ]
