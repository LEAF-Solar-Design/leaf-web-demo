#!/usr/bin/env python3
"""
Leaf web demo — full test-orchestration gate runner (CI-ready).

WHY THIS EXISTS
---------------
The suites in this repo CANNOT share one pytest process. They cross-contaminate:

  * auth suites toggle LEAF_AUTH_LIVE (a process-global env flag);
  * write / job / drawing suites share on-disk state (jobs.db, the versioned
    drawing store, authored_tools.json, broker ledger/tenants);
  * every suite boots its own broker+app on ephemeral ports — combined, their
    module-scoped fixtures collide;
  * the repo contains a `platform/` package that SHADOWS the stdlib `platform`
    module whenever the repo root lands on sys.path, so the platform suite has to
    run from a DIFFERENT cwd with its own shadow-defusing conftest.

So this runner launches EACH suite in its OWN subprocess, with the correct cwd
and a cleaned env, captures pass/fail + counts, and prints ONE scoreboard.

Special handling, all documented on the scoreboard:
  * `authored_tools.json` is RESET to {"tools": []} before the nl_router suite
    (gitignored runtime pollution otherwise makes NL routing flaky). The prior
    file is backed up into the log dir first.
  * the platform suite needs a reachable Postgres (DATABASE_URL, or
    platform/.env.local). If it is unreachable the suite is SKIPPED with a
    reason rather than reported red, unless LEAF_GATE_REQUIRE_DATABASE=1
    (native CI), which makes it a FAIL row. LEAF_GATE_DATABASE_URL hands a
    DSN to the db_gated and uses_database suites only, as their DATABASE_URL.
    That gate database is migrated ONCE before any suite starts (see
    migrate_gate_database); a failed migration fails the run with no suite run.
  * harness `npm test` + `npx tsc --noEmit` + `npx tsc -p tsconfig.build.json`
    are included.
  * `web-demo-gate` shells out to dispatch/run-local-ci.sh's demo-gate bucket,
    the adapter for web/'s golden-path oracles. It needs a POSIX bash; see _bash().
  * `studio-walk-regressions` runs the full strict Playwright regression config;
    failure, skip, empty selection and unavailable admission all fail the row.
  * the containerized harness smoke (census #13) is OPT-IN: it builds + boots
    the compose stack, so it runs only with LEAF_CONTAINER_SMOKE=1 and SKIPs
    (with reason) otherwise, or when Docker is unavailable (script exit 3).
  * a child that fails to SPAWN (OSError) or dies with no output is a FAIL row
    with an explicit note and retries like any red suite — never a runner
    crash that loses the scoreboard. Drill it with
    LEAF_GATE_FAULT_INJECT="<suite-id>:spawn" (first attempt only; see
    scripts/test_gate_runner.py, registered as gate-runner-selftest).
  * `--only` is REPEATABLE and unions its matches, a substring that matches no
    suite exits 2 rather than silently shrinking the run, and the scoreboard
    echoes the exact selection that produced it — so the printed result can be
    checked against the command that was typed.
  * a suite id registered twice exits 2 before anything runs. The id is the
    handle `--only` matches and the name of the child's log file, so a
    duplicate runs one test file twice and can answer to two different
    expected floors at once — a scoreboard that cannot say which floor the
    gate stands on.
  * `harness-audit-high` (kind="npm-audit") tells a real lockfile advisory
    apart from an npmjs.org registry outage: exit 0 is PASS, exit 1 with a
    parseable advisory JSON report is FAIL, and a registry/transport error is
    UNAVAILABLE — retried up to AUDIT_MAX_ATTEMPTS times with backoff INSIDE
    this one suite (never re-entering the outage through the generic
    --retry), never counted as a shard failure, and called out on the
    scoreboard with a "NOT PROVEN BY AUDIT" line. See run_npm_audit_suite for
    the classification (a transport signal requires line-adjacency to its own
    marker — never a bare 5xx digit anywhere in the output) and
    verify_shard_results for what an UNAVAILABLE suite costs the fan-in: never
    a free PROVEN, only a lockfile-blob-sha transitivity proof against a prior
    PASSED audit, or a FAIL naming exactly that.

USAGE
-----
    python scripts/run-all-gates.py              # run all, continue past failures (default)
    python scripts/run-all-gates.py --fail-fast  # stop at the first failing gate
    python scripts/run-all-gates.py --continue    # explicit default (run everything)
    python scripts/run-all-gates.py --only server # substring filter on suite ids
    python scripts/run-all-gates.py --only server-backbone --only harness-vitest
                                                 # repeatable: runs the UNION of both
    python scripts/run-all-gates.py --log-dir DIR # where per-suite logs land
    python scripts/run-all-gates.py --read-audit DIR # opt-in pytest read evidence
    python scripts/run-all-gates.py --jobs 6     # bounded pool; conflicts stay serial

EXIT CODE
---------
    0  iff every gate passed and every test-level skip was explicitly allowlisted
    2  nothing ran, so this is never a gate verdict: an --only substring matched
       no suite, a suite id was registered more than once, or --jobs is outside 1..16
    1  otherwise

Full per-suite output goes to <log-dir>/<suite>.log; only the scoreboard is
printed to stdout.

Pytest allowlists pin the exact reported reason. Vitest allowlists pin the
exact test file and skipped count because Vitest's default reporter does not
emit per-test skip reasons.
"""
from __future__ import annotations

import argparse
import copy
import fnmatch
import hashlib
import importlib.util
import json
import math
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import xml.etree.ElementTree as ET
from time import monotonic_ns
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import List, Optional
from urllib.parse import quote, urlparse

# Keep audit backoff instrumentation local to this runner. Patching the shared
# time module also patches subprocess's POSIX timeout wait, whose internal
# sleeps must not be mistaken for audit backoffs. Suites use subprocess.run.
time = SimpleNamespace(sleep=time.sleep, perf_counter=time.perf_counter,
                       strftime=time.strftime)

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO = SCRIPTS_DIR.parent               # .../leaf-web-demo
REPO_PARENT = REPO.parent               # cwd the platform suite runs from (e.g. C:/tmp)
SERVER = REPO / "server"
DA = REPO / "da"
HARNESS = REPO / "harness"
WEB = REPO / "web"
AUTHORED_TOOLS = SERVER / "authored_tools.json"

vitest_related_selection = None


def load_vitest_related_selection():
    # Catalog extraction copies only this runner. Listing must not require the
    # execution helper, and an unavailable helper must retain full coverage.
    global vitest_related_selection
    if vitest_related_selection is None:
        try:
            spec = importlib.util.spec_from_file_location(
                "vitest_related_selection", SCRIPTS_DIR / "ci/vitest_related_selection.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except (OSError, ImportError, SyntaxError):
            return None
        vitest_related_selection = module
    return vitest_related_selection


_VITEST_SELECTION_CACHE: dict = {}
_VITEST_SELECTION_LOCK = threading.Lock()


def collect_vitest_selection_once(policy):
    """policy.collect() once per runner process, not once per web-vitest shard.

    Each call lexes about 1,800 web sources; six shards and their retries
    repeated identical work. The key holds the collector and the whole
    environment, so a changed input recomputes. Callers get a deep copy
    because run_suite edits the decision in place.
    """
    key = (id(policy), getattr(policy, "collect", None), str(REPO),
           tuple(sorted(os.environ.items())))
    with _VITEST_SELECTION_LOCK:
        cached = _VITEST_SELECTION_CACHE.get(key)
        if cached is None:
            cached = policy.collect(REPO, os.environ)
            _VITEST_SELECTION_CACHE.clear()
            _VITEST_SELECTION_CACHE[key] = cached
        return copy.deepcopy(cached)

# Defensive: never let the repo root shadow the stdlib `platform` module inside
# THIS process. The runner only shells out, so it needs no repo imports.
sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() != REPO]

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

_PARKED_AGENT_ROUTER_REASON = re.escape(
    "PARKED at the 2026-07-21 merge resolution (spine x sessions-wire): "
    "this exercises a section-18 surface replaced by the section-2.1 lane "
    "(approvals resolve against session_store; site.py serves the reviewed "
    "builtin-only catalog + canned artifact). Restore at spine unification."
)


def strip_ansi(s: str) -> str:
    return _ANSI.sub("", s)


# --------------------------------------------------------------------------- #
# suite model
# --------------------------------------------------------------------------- #
@dataclass
class Suite:
    id: str                 # short id (scoreboard row + log filename)
    label: str              # human label
    kind: str               # pytest | vitest | tsc
    cwd: Path
    argv: List[str]         # command argv (python -m pytest ... / npm ... / npx ...)
    expected: Optional[int] # minimum executed test count (None for pass/fail-only)
    # Pytest skips fail the gate unless their reported reason matches one of
    # these regular expressions. This keeps environmental exceptions explicit
    # instead of letting any skipped assertion count as a passing test.
    allowed_skip_reasons: tuple[str, ...] = ()
    # Vitest does not report skip reasons. Pin the exact skipped file and count
    # for each deliberate environment-gated integration group instead.
    allowed_vitest_skips: tuple[tuple[str, int], ...] = ()
    reset_authored: bool = False   # reset authored_tools.json before this suite
    db_gated: bool = False         # SKIP unless the platform DB is reachable
    # A db_gated suite whose PostgreSQL proof is known broken against a real gate
    # database: SKIP by name with this reason instead of failing every build.
    # Each use names its follow-up; remove the reason when the proof is fixed.
    db_deferred: str = ""
    # Receives the gate's DSN as DATABASE_URL and holds the postgres lock. Only
    # these suites (and db_gated ones) see LEAF_GATE_DATABASE_URL: an ambient
    # DATABASE_URL flips unrelated code into PostgreSQL mode (customization
    # binding resolution, platform_link), so CI never exports it globally.
    uses_database: bool = False
    # Extra environment variables that receive the SAME gate DSN alongside
    # DATABASE_URL, for suites whose tests gate on their own variable name.
    # Injected only when the gate hands this suite a database.
    db_env_aliases: tuple[str, ...] = ()
    # Skip reasons tolerated ONLY while no gate database reached this suite (a
    # DB-less checkout or the hermetic GitHub test-gate). Once the gate injects
    # its DSN, a skip with one of these reasons FAILS the suite, so native CI,
    # which starts its own PostgreSQL, can never go green on a skipped proof.
    database_skip_reasons: tuple[str, ...] = ()
    opt_in_env: str = ""           # SKIP unless this env flag is truthy (opt-in suite)
    timeout_s: int = 900           # per-attempt subprocess timeout
    requires_linux: bool = False  # unavailable, never a passing skip, elsewhere
    read_audit_dir: Optional[Path] = None  # runtime-only opt-in evidence destination


@dataclass
class Result:
    suite: Suite
    status: str             # PASS | FAIL | SKIP
    got: str                # got count (or "-"/"skip")
    seconds: float
    note: str = ""
    log_path: Optional[Path] = None
    counts: dict = field(default_factory=dict)
    test_report: dict = field(default_factory=dict)
    skipped_by_gate: str = ""
    process_capture: dict = field(default_factory=dict)
    attempts: int = 1             # physical launcher calls, including QUEUED
    queued_seconds: float = 0.0   # waits only; excluded from seconds
    queued_exhausted: bool = False
    attempt_seconds: Optional[float] = None
    queued_budget_used: float = 0.0  # preserve the budget across generic retries
    vitest_selection: dict = field(default_factory=dict)


def _py_pytest(*targets: str) -> List[str]:
    return [sys.executable, "-m", "pytest", *targets, "-q", "--color=no",
            "-r", "s", "-p", "no:cacheprovider"]


def _gate_selftest_workers() -> int:
    """Bound xdist by the local CPU budget, with 0 or 1 selecting serial pytest."""
    try:
        requested = int(os.environ.get("LEAF_GATE_SELFTEST_WORKERS", "4"))
        cpu_limit = int(os.environ.get("LEAF_CI_CPUS", "4"))
    except ValueError:
        return 1
    return max(1, min(requested, cpu_limit, int(_effective_cpus()), 4))


def _unprivileged_pytest(target: str) -> List[str]:
    if not sys.platform.startswith("linux"):
        return _py_pytest(target)
    # Keep the literal pytest token for reporting_command's plugin injection.
    return [sys.executable, "-I", str(SCRIPTS_DIR / "ci/run_unprivileged_pytest.py"),
            *_py_pytest(target)[2:]]


def _npm() -> str:
    if os.name == "nt":
        return shutil.which("npm.cmd") or shutil.which("npm") or "npm.cmd"
    return shutil.which("npm") or "npm"


def _npx() -> str:
    if os.name == "nt":
        return shutil.which("npx.cmd") or shutil.which("npx") or "npx.cmd"
    return shutil.which("npx") or "npx"


# Standard Git for Windows install paths — the only bash on a Windows box that
# sees this repo at its Windows path.
_GIT_BASH_WIN = (
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
)


def _is_wsl_launcher(path: str) -> bool:
    r"""True for %SystemRoot%\System32\bash.exe — the WSL launcher, not a shell.

    It runs a Linux distro with a /mnt/c view of the tree, so a script started
    through it reports `uname -sm` as "Linux x86_64" and cannot execute the
    Windows node_modules bin shims. dispatch/run-local-ci.sh branches on exactly
    those two signals: it would conclude the deps are unusable and unpack
    web/vendor/node_modules-linux-x64.tar.gz OVER the Windows web/node_modules
    that the web-build / web-customization-check / web-staging-fixes-check
    suites need — one suite silently breaking three others.
    """
    try:
        system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
        return Path(path).resolve().parent == system32.resolve()
    except OSError:
        return False


def _bash() -> str:
    """POSIX bash for `script` suites whose argv is a shell script.

    On Windows, shutil.which("bash") resolves to the System32 WSL launcher on
    any machine with WSL installed, so prefer Git Bash and never fall through to
    that shim: with no usable bash, return the canonical Git Bash path so the
    suite fails to spawn with a FAIL row naming the missing binary rather than
    running somewhere that corrupts the other suites' dependencies.
    """
    if os.name != "nt":
        return shutil.which("bash") or "bash"
    for candidate in _GIT_BASH_WIN:
        if Path(candidate).is_file():
            return candidate
    found = shutil.which("bash")
    return found if found and not _is_wsl_launcher(found) else _GIT_BASH_WIN[0]


def normalize_spawn_command(
    argv: List[str], *, os_name: Optional[str] = None,
    command_interpreter: Optional[str] = None,
) -> tuple[List[str] | str, bool, Optional[str]]:
    """Route Windows command shims through cmd.exe with Windows quoting."""
    normalized = [str(arg) for arg in argv]
    platform_name = os.name if os_name is None else os_name
    if platform_name != "nt" or Path(normalized[0]).suffix.lower() not in (".cmd", ".bat"):
        return normalized, False, None
    interpreter = command_interpreter or os.environ.get("COMSPEC") or "cmd.exe"
    return subprocess.list2cmdline(normalized), True, interpreter


# B1 file-by-file ownership audit. All owners target the entire file, with no
# -k/-m/--deselect or opt-in flag. Database cases retain the gate DATABASE_URL;
# *_static cases need no migration, except db_primitives whose owner also gets
# DATABASE_URL. SIP owners use platform/ as cwd; paths in their imports and DB
# configuration are __file__-relative. The single_owner collection guard proves
# identical nodes, rootdir and conftest chains under both registered setups.
# Alias grep for EVERY exclusion below:
#   rg -n 'OVERLAY_PG_URL|ANNOTATION_PG_URL' platform -g '*.py'
# Only test_overlay_store_postgres.py, test_annotation_store_postgres.py and
# bsp43_pg_probe.py match. None is imported by these files or their imported
# platform modules (bsp43_pg_probe.py only by test_bsp43_checkout_custody_postgres.py);
# all remain in platform. Thus the aliases absent from the owners are unread.
PLATFORM_SINGLE_OWNER_FILES = {
    "test_org_invitations.py": "platform-org-invitations",
    "test_project_editor_publication.py": "platform-project-editor-publication",
    "test_native_service_binding.py": "platform-native-service-binding",
    "test_tenant_cost_store.py": "platform-tenant-cost-store",
    "test_aps_cost_sync.py": "platform-aps-cost-sync",
    "test_billing_statement.py": "platform-billing-statement",
    "test_addon_settings_api.py": "platform-addon-settings-api",
    "test_sip_r3b_tools.py": "platform-sip-r3b-tools",
    "test_sip_r3b_chain.py": "platform-sip-r3b-chain",
    "test_sip_r3a_graph.py": "platform-sip-r3a-graph",
    "test_sip_r5_admission.py": "platform-sip-r5-admission",
    "test_sip_r6_outputs.py": "platform-sip-r6-outputs",
    "test_sip_w1c_exchange.py": "platform-sip-w1c-exchange",
    "test_sip_r14_exchange.py": "platform-sip-r14-exchange",
    "test_sip_r14_sizing.py": "platform-sip-r14-sizing",
    "test_sip_r4_jobs.py": "platform-sip-r4-jobs",
    "test_sip_r2_publication.py": "platform-sip-r2-publication",
    "test_sip_r1_checkout.py": "platform-sip-r1-checkout",
    "test_sip_r3c_multi_add.py": "platform-sip-r3c-multi-add",
    "test_sip_r3e_groups.py": "platform-sip-r3e-groups",
    "test_sip_r3d_conductors.py": "platform-sip-r3d-conductors",
    "test_ios_ship_source_catalog.py": "platform-ios-ship-source-catalog",
    "test_ios_ship_source_catalog_static.py": "platform-ios-ship-source-catalog-static",
    "test_demo_session_deps.py": "platform-demo-session-deps",
    "test_org_acceptance.py": "platform-org-acceptance",
    "test_ledger_static.py": "platform-static",
    "test_hashing_static.py": "platform-static",
    "test_replay_static.py": "platform-static",
    "test_evidence_freeze_static.py": "platform-static",
    "test_db_primitives_static.py": "platform-static",
    "test_db_readiness_static.py": "platform-static",
    "test_demo_inventory_contract_static.py": "platform-static",
    "test_db_schema_proof_static.py": "platform-static",
    "test_overlay_store_static.py": "platform-static",
    "test_ios_ship_schema_static.py": "platform-static",
    "test_annotation_store_static.py": "platform-static",
    "test_soft_delete_guard_static.py": "platform-static",
    "test_identity_display_name_static.py": "platform-static",
    "test_binding_grant_static.py": "platform-static",
    "test_binding_grant_issuance_static.py": "platform-static",
    "test_org_self_provision_gate_static.py": "platform-static",
    "test_org_export_scope_static.py": "platform-static",
    "test_campaign_plan_policy_static.py": "platform-static",
    "test_web_page_template_static.py": "platform-static",
    "test_drawing_import_contract_static.py": "platform-static",
}

# Keys are repository-relative files, never suite IDs or filename patterns.
# An owner losing DATABASE_URL for a database case must retain the overlap here.
JUSTIFIED_DUPLICATE_NODES: dict[str, str] = {}


_WEB_VITEST_SHARDS = 6
_WEB_VITEST_IDS = frozenset(f"web-vitest-{shard}" for shard in range(1, _WEB_VITEST_SHARDS + 1))
_VITEST_MAX_WORKERS_CAP = 4


def resolve_vitest_max_workers(
        cpus: float, mem_bytes: Optional[int], override: Optional[str] = None) -> int:
    """Container-quota-capped Vitest worker count (2..4; LEAF_VITEST_MAX_WORKERS overrides 1..4)."""
    raw = os.environ.get("LEAF_VITEST_MAX_WORKERS") if override is None else override
    if isinstance(raw, str) and raw.strip().isdigit():
        parsed = int(raw.strip())
        if 1 <= parsed <= _VITEST_MAX_WORKERS_CAP:
            return parsed
    cpu_workers = max(2, min(_VITEST_MAX_WORKERS_CAP, int(cpus // 2)))
    if mem_bytes is not None:
        if mem_bytes < 8 * 2 ** 30:
            return 2
        if mem_bytes < 10 * 2 ** 30:
            return min(cpu_workers, 3)
    return cpu_workers


def _apply_vitest_max_workers(argv: List[str], workers: int) -> List[str]:
    return [f"--maxWorkers={workers}" if arg.startswith("--maxWorkers=") else arg for arg in argv]


# harness-vitest ran with Vitest's default worker count (one per core) beside
# web Vitest and Playwright, peaking near 1.5 GiB on its own. Capped at 3, and at
# 2 below 10 GiB or when memory is unreadable. Applied at run time, so the
# catalog argv and fingerprint are unchanged.
_HARNESS_VITEST_ID = "harness-vitest"
_HARNESS_VITEST_MAX_WORKERS_CAP = 3


def resolve_harness_vitest_max_workers(cpus: float, mem_bytes: Optional[int]) -> int:
    workers = min(_HARNESS_VITEST_MAX_WORKERS_CAP, resolve_vitest_max_workers(cpus, mem_bytes))
    if mem_bytes is None or mem_bytes < 10 * 2 ** 30:
        workers = min(workers, 2)
    return workers


def _with_vitest_max_workers(argv: List[str], workers: int) -> List[str]:
    """Replace an existing --maxWorkers=, or append one after the npm `--` separator."""
    if any(arg.startswith("--maxWorkers=") for arg in argv):
        return _apply_vitest_max_workers(argv, workers)
    tail = [] if "--" in argv else ["--"]
    return [*argv, *tail, f"--maxWorkers={workers}"]


def _x04_intake_selection_suites(files: tuple[str, ...]) -> List[Suite]:
    # Floors measured on Linux via pytest --collect-only (585/523/432/577 = 2,117 total).
    floors = (580, 520, 430, 570)
    suites = []
    for idx, floor in enumerate(floors):
        sid = "server-x04-intake-selection" if idx == 0 else f"server-x04-intake-selection-{idx + 1}"
        slice_files = list(files[idx::4])
        suites.append(Suite(
            sid, f"server X04 module and dependency replay ({idx + 1}/4)", "pytest",
            SERVER, _py_pytest(slice_files[0]) + slice_files[1:], floor))
    return suites


def build_suites() -> List[Suite]:
    repo_name = REPO.name  # "leaf-web-demo"
    platform_argv = _py_pytest(f"{repo_name}/platform/tests")
    # conftest's pytest_ignore_collect returns False and overrides --ignore.
    # Explicit targets avoid that hook while discovering new files each build.
    platform_argv[3:4] = [
        f"{repo_name}/platform/tests/{path.name}"
        for path in sorted((REPO / "platform" / "tests").glob("test_*.py"))
        if path.name not in PLATFORM_SINGLE_OWNER_FILES
    ]
    suites: List[Suite] = [
        # Executed-count floors: seventeen were re-baselined on 2026-07-25
        # because they sat BELOW their suite's real executed count. A low floor
        # is legal, coverage_verdict PASSes it with an "(executed-count drift:
        # ...)" note, which is exactly the hazard: such a suite can silently
        # lose tests down to the floor and still report green. Every
        # replacement is a MEASURED executed count (passed, skips excluded),
        # taken one file per pytest subprocess from the suite's registered cwd
        # and re-confirmed through this runner at --retry 0.
        # Two were deliberately left alone, each for a reason recorded at its
        # own Suite(...) below: `platform` (re-baselining it needs a live
        # Postgres, and the test-gate workflow is hermetic) and
        # `server-customization-adversarial` (Linux and Windows execute
        # different counts, so no single number is honest for both).
        # `platform` HAS since been re-baselined: 199 -> 223 (an interim bump of
        # exactly what one new file added) -> 234 -> 235, the last two each a
        # measured green count on a pristine database.
        # `server-customization-adversarial` was for a while the only
        # floor still pinned BELOW its CI executed count -- 17 is the Windows
        # count, Linux CI executes 19 and reports drift -- because no single
        # number is honest for both. Details at each Suite(...) below.
        #
        # Second re-baseline, 2026-08-13: THIRTY-EIGHT more floors had drifted
        # below their executed counts, so the 2026-07-25 pass held for about
        # three weeks. That is the shape of the problem -- a floor decays every
        # time a PR adds a test to an already-registered file and does not
        # touch this line, and nothing turns red when it happens. Same method as
        # above: one file per pytest subprocess from the suite's registered cwd,
        # then re-confirmed through this runner at --retry 0 (wall 713s).
        #   server-agent-approvals 19 -> 24     server-agent-gate 55 -> 57
        #   server-auth 11 -> 14                server-auth-vocab-freeze 11 -> 18
        #   server-author-quota 57 -> 64        server-canonical-worker 24 -> 25
        #   server-authored-execution-live-gate 13 -> 25
        #   server-catalog-version-pin 21 -> 23 server-contract-freeze 8 -> 14
        #   server-customization-async-stage 47 -> 51
        #   server-customization-postgres-contract 9 -> 11
        #   server-customization-runtime 26 -> 50
        #   server-customization-store 8 -> 11  server-dependency-health 17 -> 20
        #   server-deployment-source-identity 9 -> 14
        #   server-drawings-bootstrap 18 -> 23  server-engine-registry-scripts 5 -> 7
        #   server-guest-purge 13 -> 14         server-guest-uploads 57 -> 61
        #   server-hardening-1c 12 -> 57        server-hardening-2b 15 -> 17
        #   server-live-mutation-plan 30 -> 34  server-marathon-orchestration 17 -> 18
        #   server-mcp-gateway-authority 21 -> 55  server-microvm 14 -> 20
        #   server-ops-metrics 13 -> 22         server-overlay-registry 55 -> 56
        #   server-overlay-routes-stream 8 -> 11   server-platform-customize 41 -> 95
        #   server-postgres-container-wiring 48 -> 49
        #   server-session-annex-store 27 -> 28 server-session-store 20 -> 24
        #   server-sessions-router 45 -> 46     server-sessions-routes 41 -> 43
        #   server-submit-latency-metric 11 -> 23  server-turn-runner 24 -> 62
        #   server-wave2-trust-boundary 13 -> 14   server-wave5 15 -> 21
        # EIGHT other suites also execute above their floors and were left
        # alone, because for them the floor is a CI MINIMUM and the local count
        # is the wrong input: each either declares allowed_skip_reasons, is
        # db_gated, or carries a skipif/pytest.skip/importorskip that fires in a
        # different environment. They are server-wave3 (the recorded case:
        # raising 13 to the local count red-failed CI at 13 executed),
        # server-agent-gate-postgres, server-broker-upload-resolver,
        # server-customization-adversarial, server-drawing-authority-postgres,
        # server-guest-fail-closed, server-product-capability-catalog and
        # server-session-store-postgres. The 38 raised above are the complement:
        # each ran with ZERO skips and carries no conditional-skip construct
        # anywhere in its file, and server/tests/conftest.py has no skip
        # machinery either, so there is no environment where they execute fewer.
        # (`server-customization-adversarial`'s own 17-vs-19 note is now stale
        # in its numbers -- Windows measured 21 executed, 2 skipped, on
        # 2026-08-13 -- but not in its conclusion, so its floor still stands.)
        # --- server/ (cwd=server): each file is its OWN pytest process --- #
        # Solar W1 parity corpus, thirteen merges 2026-09-17..18; unregistered until W5-A0.
        Suite("server-w1-design-graph", "server tests/test_w1_design_graph.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_design_graph.py"), 23),
        Suite("server-w1-cloud-solve-probe", "server tests/test_w1_cloud_solve_probe.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_cloud_solve_probe.py"), 59,
              allowed_skip_reasons=(r"live staging probe is opt-in",)),
        Suite("server-w1-graph-versions", "server tests/test_w1_graph_versions.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_graph_versions.py"), 18),
        # sf-solar-ground-graph: Ground frames with tracker metadata on the shared W1 graph contract.
        Suite("server-solar-ground-graph", "server tests/test_solar_ground_graph.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_ground_graph.py"), 48),
        # sf-solar-ground-graph-topology: typed L1/L2 equipment topology on the shared design graph.
        Suite("server-solar-ground-topology", "server tests/test_solar_ground_topology.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_ground_topology.py"), 50),
        # sf-solar-ground-graph-routes: output invalidation for L1/L2 topology edits.
        Suite("server-solar-ground-invalidation", "server tests/test_solar_ground_invalidation.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_ground_invalidation.py"), 20),
        # sf-solar-ground-graph-route-kinds: feeder and trench route kinds, conductor pathways, feeder currency.
        Suite("server-solar-ground-route-kinds", "server tests/test_solar_ground_route_kinds.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_ground_route_kinds.py"), 61),
        # sf-solar-ground-graph-scale piece 1: exact expansion; 96 cases + 4 template/row guards = 100.
        Suite("server-solar-ground-graph-codec", "server tests/test_solar_ground_graph_codec.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_ground_graph_codec.py"), 100),
        # sf-w3-conversion-graph piece 1: compact Ground frames in the graph contract; 41 cases.
        Suite("server-solar-ground-compact-graph", "server tests/test_solar_ground_compact_graph.py", "pytest",
              SERVER, _py_pytest("tests/test_solar_ground_compact_graph.py"), 41),
        # sf-w3-conversion-graph-consumers: coverage, sync, correction, export currency and settings on
        # compact Ground frames, each equal to the expansion; 25 cases (sf-w3-string-tools-compact moved
        # the three add/multi-add/midpoint refusal rows to the string-tools suite as successes).
        Suite("server-solar-ground-compact-consumers", "server tests/test_solar_ground_compact_consumers.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_compact_consumers.py"), 25),
        # sf-w3-compact-export-currency: require_current_export and upstream_basis give a compact Ground
        # graph, its partial compaction and its expansion the same answer; full site without expansion; 32 cases.
        Suite("server-solar-ground-export-currency", "server tests/test_solar_ground_export_currency.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_export_currency.py"), 32),
        # sf-w3-string-tools-compact: the nine string tools on slot panels of compact Ground frames, each
        # equal to the expansion, rooftop byte-identical; 30 cases.
        Suite("server-solar-ground-compact-string-tools", "server tests/test_solar_ground_compact_string_tools.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_compact_string_tools.py"), 30),
        # sf-w3-string-decode-memo: each compact Ground block's rows decoded once per process (bounded
        # memo in the codec) and slot views built only for the slots a string tool names; 30 cases.
        Suite("server-solar-ground-string-decode-memo", "server tests/test_solar_ground_string_decode_memo.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_string_decode_memo.py"), 30),
        # sf-w3-conversion-graph piece 2: the physical head's trackers as compact Ground frames; 87 cases.
        Suite("server-solar-ground-conversion", "server tests/test_solar_ground_conversion.py", "pytest",
              SERVER, _py_pytest("tests/test_solar_ground_conversion.py"), 94),
        # sf-units-ground-conversion: converted Ground frame geometry is metres in both drawing units; 11 cases (inches left the unsupported list with #3687).
        Suite("server-solar-ground-conversion-units", "server tests/test_solar_ground_conversion_units.py", "pytest",
              SERVER, _py_pytest("tests/test_solar_ground_conversion_units.py"), 11),
        # The graph validator decides RFC 3339 date-time itself (2026-10-01, sf-graph-date-time-deterministic):
        # one module-local rule on a FormatChecker that knows only date-time, shared with the conversion
        # kernel, so a host without the optional rfc3339_validator package refuses what every other host
        # refuses. Three rows run a child interpreter with the package absent, accepting all and refusing
        # all, and pin one table digest. Inputs are authored in the file, so the floor is the exact count
        # on every runner. COUNTED: 11 unparametrized tests + 18 accepted + 49 refused + 3 hosts = 81.
        Suite("server-solar-graph-date-time", "server tests/test_solar_graph_date_time.py", "pytest",
              SERVER, _py_pytest("tests/test_solar_graph_date_time.py"), 81),
        # sf-solar-electrical-bridge: the kernel state to design graph topology mapping, both ways.
        Suite("server-solar-electrical-bridge", "server tests/test_solar_electrical_state_bridge.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_electrical_state_bridge.py"), 83),
        # sf-solar-electrical-bridge-routes: homerun and feeder routes projected both ways beside the legacy
        # equipment bridge (C4, C5, C10). Hermetic and nothing skips: 96 + 30 correction cases = 126.
        Suite("server-solar-electrical-route-bridge", "server tests/test_solar_electrical_route_bridge.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_electrical_route_bridge.py"), 126),
        # sf-w2-combiners piece one: the recorded combiner intake bound to the graph, LEAFCOMBINERAUTO run on
        # the route bridge state and persisted (C5: 14 combiners, 346 homerun routes, 14 feeders). Hermetic
        # and nothing skips: 31 + 9 parametrized refusals + 22 single tests + 31 correction cases = 93.
        Suite("server-solar-combiner-graph", "server tests/test_solar_combiner_graph.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_combiner_graph.py"), 93),
        Suite("server-solar-feeder-graph", "server tests/test_solar_feeder_graph.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_feeder_graph.py"), 19),
        # Drawing-unit invariance, bridge overrides and outline refusals: 15 hermetic cases.
        Suite("server-solar-feeder-units", "server tests/test_solar_feeder_units.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_feeder_units.py"), 15),
        # Drawing-unit reconstruction and inch-kernel combiner equivalence: 44 hermetic cases.
        Suite("server-solar-combiner-units", "server tests/test_solar_combiner_units.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_combiner_units.py"), 44),
        # 31 -> 35 on 2026-09-22: the zone-aware entry point (group_panels_by_zone,
        # the port of BuildAndSaveGroupsForZone) added four hermetic, unparametrized
        # tests. Nothing in this file skips, so the count is the same on every runner.
        Suite("server-w1-panel-group-kernel", "server tests/test_w1_panel_group_kernel.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_panel_group_kernel.py"), 38),
        # Intake panel groups: kernel matrices, deterministic commits, and Studio receipt replay.
        Suite("server-solar-tool-panel-groups", "server tests/test_solar_tool_solar_panel_groups.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_tool_solar_panel_groups.py"), 89),
        Suite("server-s02-decorated-panel-blocks", "server S02 decorated module outlines", "pytest", SERVER,
              _py_pytest("tests/test_s02_decorated_panel_blocks.py"), 14),
        Suite("server-s02-geometry-only-groups", "server S02 imported tracking geometry groups", "pytest", SERVER,
              _py_pytest("tests/test_s02_geometry_only_groups.py"), 12),
        Suite("server-s02-grouped-graph-budget", "server S02 saved graph and request budgets", "pytest", SERVER,
              _py_pytest("tests/test_s02_grouped_graph_budget.py"), 6),
        Suite("server-s02-report-row-angle", "server S02 bounded imported report rotation", "pytest", SERVER,
              _py_pytest("tests/test_s02_report_row_angle.py"), 17),
        Suite("server-s02-partial-tracking", "server S02 explicit partial tracking provenance", "pytest", SERVER,
              _py_pytest("tests/test_s02_partial_tracking.py"), 17),
        # S16 electrical zones (2026-09-22): the create/assign builtin and the
        # partition the plugin keeps. Hermetic (a graph seeded in the test, no
        # network, no fixture), so the floor is the exact count on every runner:
        # 7 unparametrized tests + 3 parametrizations over literal lists
        # (2 + 9 + 5 = 16) = 23.
        Suite("server-w1-electrical-zones", "server tests/test_w1_electrical_zones.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_electrical_zones.py"), 23),
        # S19 panel-group delete-all (2026-09-22): the drawing-wide delete builtin, the
        # panels and zones it leaves alone, and the references it refuses to leave
        # dangling. Hermetic (a graph seeded in the test, no network, no fixture), so
        # the floor is the exact count on every runner: 10 unparametrized tests + one
        # parametrization over 7 literal malformed requests = 17.
        Suite("server-w2-panel-group-delete", "server tests/test_w2_panel_group_delete.py", "pytest", SERVER,
              _py_pytest("tests/test_w2_panel_group_delete.py"), 17),
        # S20 panel-remove (2026-09-22): the scoped removal builtin, the group and the
        # panel it leaves intact, the rectangular matrix with an emptied cell, and the
        # references it refuses to leave dangling. Hermetic (a graph seeded in the test,
        # no network, no fixture), so the floor is the exact count on every runner:
        # 14 unparametrized tests + one parametrization over 9 literal malformed
        # requests = 23.
        Suite("server-w2-panel-remove", "server tests/test_w2_panel_remove.py", "pytest", SERVER,
              _py_pytest("tests/test_w2_panel_remove.py"), 23),
        # S21 string-delete (2026-09-22): the scoped circuit delete builtin, the panels
        # and groups it leaves in place, the solve coverage it recomputes for the panels
        # it unwires, deleting every circuit at once, and the references it refuses to
        # leave dangling. Hermetic (a graph seeded in the test, no network, no fixture),
        # so the floor is the exact count on every runner: 12 unparametrized tests + one
        # parametrization over 8 literal malformed requests = 20.
        Suite("server-w2-string-delete", "server tests/test_w2_string_delete.py", "pytest", SERVER,
              _py_pytest("tests/test_w2_string_delete.py"), 20),
        # S23 string-single-add (2026-09-22): the single-circuit add builtin, the named
        # ORDER it commits, the circuit shorter than every solved one it accepts, the
        # existing circuits and groups it leaves byte-identical, the solve coverage it
        # recomputes for the panels it wires, and the four refusals (unknown panel,
        # already wired, repeated panel, longer than the drawing's sized length).
        # Hermetic (a graph seeded in the test, no network, no fixture), so the floor is
        # the exact count on every runner: 17 unparametrized tests + one parametrization
        # over 8 literal malformed requests = 25.
        Suite("server-w2-string-add", "server tests/test_w2_string_add.py", "pytest", SERVER,
              _py_pytest("tests/test_w2_string_add.py"), 25),
        # S24 panel-add (2026-09-22): the scoped claim builtin, the group that takes the
        # named panels and the groups, panels and zones it leaves byte-identical, the
        # emptied slot it reuses before the matrix grows by a whole row, the circuit
        # order a wired panel brings into the frame sequence, and the four refusals
        # (unknown group, unknown panel, a panel already in some group, a repeated
        # panel). Hermetic (a graph seeded in the test, no network, no fixture), so the
        # floor is the exact count on every runner: 17 unparametrized tests + one
        # parametrization over 9 literal malformed requests = 26.
        Suite("server-w2-panel-add", "server tests/test_w2_panel_add.py", "pytest", SERVER,
              _py_pytest("tests/test_w2_panel_add.py"), 26),
        # S25 string-combo (2026-09-22): the literal port of the licensed plugin's
        # StringComboCalculator.StringComboFunc, run against the plugin's OWN NUnit
        # cases (Tests/Tests/StringComboCalculatorTests.cs), the zero sentinel it
        # returns when no two adjacent lengths fit the count, the flattened Sequences
        # MULTISTRING sends to the solver, and the captured (14, 27) -> 14 + 13 case.
        # Pure (no graph, no network, no fixture), so the floor is the exact count on
        # every runner: 17 unparametrized tests + one parametrization over the 10 C#
        # ConservationLaw rows + one over 8 literal out-of-range arguments = 35.
        Suite("server-w2-string-combo", "server tests/test_solar_string_combo.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_string_combo.py"), 35),
        # S26 NEC port (2026-09-22): server/solar_nec.py, the literal port of the
        # licensed plugin's four NEC engines (AC voltage drop, ampacity correction,
        # Chapter 9 conduit fill, 240.6(A)/250.122 OCPD and EGC sizing) plus the C#
        # number formatters its strings depend on. Three layers: the formatters, the
        # plugin's OWN NUnit cases ported from NecConduitFillEngineTests.cs and
        # NecOcpdSizingTests.cs, and every probe in the six licensed DEMO capture
        # files reproduced by COMPUTING it through Studio's ported scenario lists.
        # Hermetic and skip-free on every runner: the capture is not committed here,
        # so its expected values are transcribed into the test file and the two
        # capture-reading tests assert the capture is present as a whole or not at
        # all rather than skipping. Floor MEASURED at 221 on the first green run
        # (2026-09-22, 1.6 s): 36 test functions, 24 of them parametrized over
        # literal lists.
        Suite("server-solar-nec", "server tests/test_solar_nec.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_nec.py", "tests/test_core_host_client.py", "tests/test_nec_authority.py"), 221),
        # S28 probe calculations (2026-09-22): server/solar_probe_calcs.py, the
        # literal port of four more licensed engines (PanelGroupTradeCalculator
        # .SnakeOrder, ProjectSummary.ToCsv/ToJson, ShadeLimitAngleCalculator with
        # BacktrackingCalculator and SunPositionCalculator, and
        # TorqueTubeShadeCalculator) plus the C# "R" formatter and the
        # round-half-to-EVEN rule BucketCoordinate uses. Three layers: the
        # formatters, the plugin's OWN NUnit cases ported from
        # PanelGroupTradeCalculatorTests.cs, LeafTorqueTubeShadeTests.cs,
        # LeafShadeLimitTests.cs, LeafShadeLimitExternalReferenceTests.cs and
        # ProjectSummaryReportTests.cs, and every probe in the four licensed DEMO
        # captures reproduced by COMPUTING it. Unlike server-solar-nec the capture
        # IS committed here (docs/parity/evidence/probes/demo-probes-20260923), so
        # the suite reads the artifact rather than a transcription and still never
        # skips. Floor MEASURED at 163 on the first green run (2026-09-22, 2.1 s):
        # 34 test functions, 16 of them parametrized over literal lists or over the
        # capture's own probes.
        Suite("server-solar-probe-calcs", "server tests/test_solar_probe_calcs.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_probe_calcs.py"), 163),
        # S27 autofill (2026-09-22): the literal port of the licensed plugin's
        # OptimalPlanSolver and SnakePanelSelector -- IsFeasibleCount and the nearest
        # feasible count, the targets DP with its scan-order tie-break, the zone
        # boundary a trade cannot cross, chain routing across twelve groups, the snake's
        # pick on the receiver-facing edge, and the 2026-09-23 captured rooftop case
        # (28 removals, then exactly panel 8201 from the 71-panel group to the
        # 137-panel one) COMPUTED from the committed intake. S30 (2026-09-22) adds the
        # builtin's revert_corrections on a graph seeded in the test file: the captured
        # round trip puts 8201 back in the 71-panel group with every panel in its own
        # matrix cell again, a chain reverts hop by hop backwards, and a graph that is
        # not in the auto-filled state is refused before anything moves. Offline (the
        # committed rooftop intake only; no network), so the floor is the exact count on
        # every runner: 19 unparametrized tests + one parametrization over 12 literal
        # feasibility rows + one over 5 nearest-count rows + one over 6 literal malformed
        # plans + one over 7 literal malformed revert requests = 49.
        Suite("server-w2-autofill", "server tests/test_solar_autofill.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_autofill.py"), 49),
        # S31 harness and BOM ports (2026-09-22): server/solar_harness_bom.py, the
        # literal port of three more licensed engines (HarnessCablePlanner, the
        # harness BOM builder, and the tracker BOM builder with the empty and
        # null-input variants the EMPTY demo exercises). Three layers: the harness
        # planner's own arithmetic, the plugin's OWN NUnit cases where they exist
        # under Tests/Tests/, and every probe in the four licensed DEMO captures
        # reproduced by COMPUTING it through Studio's ported scenario lists. The
        # capture IS committed here (docs/parity/evidence/probes/demo-probes-20260923),
        # so the suite reads the artifact rather than a transcription and never
        # skips; the XLSX halves go through server/solar_xlsx.py, which compares
        # cell VALUES per contract rule E5 and not styling. Floor MEASURED at 155
        # on the first green run (2026-09-22, 0.8 s).
        Suite("server-solar-harness-bom", "server tests/test_solar_harness_bom.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_harness_bom.py"), 155),
        # S32 terrain and irradiance ports (2026-09-23): server/solar_terrain.py, the
        # literal port of six more licensed engines (CutFillHeatmapCalculator,
        # HorizonProfileCalculator, InPlaneIrradianceCalculator's isotropic, HDKR and
        # Perez 1990 models, GradingPadCalculator, TerrainProfileCalculator, and
        # CapacityIterationCalculator over TrackerRowGenerator) on the shared
        # TerrainGridInterpolator. Two layers: every licensed probe in the six
        # committed DEMO captures (docs/parity/evidence/probes/demo-probes-20260923)
        # reproduced by COMPUTING it, one case per licensed row collected from the
        # committed file so the suite never skips, and the plugin's OWN NUnit cases
        # for these engines. Floor COUNTED at 356 from the collected cases (240 capture
        # checks, 221 of them one per licensed row, plus 116 ported NUnit cases);
        # the first green run is the measurement.
        Suite("server-solar-terrain", "server tests/test_solar_terrain.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_terrain.py"), 356),
        # W5 ground ports (2026-09-23): server/solar_ground_terrain.py (terrain import
        # from 3D faces, the committed terrain grid, the slope mesh, tracker slope
        # violations and their clear) and server/solar_ground_frames.py (frame generate,
        # collision, piling, pile length range). Both take and return NEUTRAL structures
        # only (S37): the plugin's drawing storage encoding is not in this public repo.
        # Each suite ports the plugin's own unit tests case for case and adds the
        # hand-computed rules, bounds and refusals; every input is authored in the file,
        # so the floor is the exact count on every runner. COUNTED from the collected
        # cases: terrain 81 tests + 36 more parametrizations = 117, frames 95 tests.
        Suite("server-solar-ground-terrain", "server tests/test_solar_ground_terrain.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_terrain.py"), 117),
        Suite("server-solar-ground-frames", "server tests/test_solar_ground_frames.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_frames.py"), 104),
        # W5 second ground batch (2026-09-23, contract G20-G22): terrain analytics (slope map,
        # survey colours, pad grading, terrain CSV byte for byte), layout (module spec, row spacing,
        # tracker and SAT layout, setbacks) and the arrays store with the PVsyst scene export. Every
        # input is authored in the file or read from the committed intake, so each floor is the exact
        # count, MEASURED on the first green run.
        Suite("server-solar-ground-analysis", "server tests/test_solar_ground_analysis.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_analysis.py"), 98),
        Suite("server-solar-ground-layout", "server tests/test_solar_ground_layout.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_layout.py"), 42),
        Suite("server-solar-ground-scene", "server tests/test_solar_ground_scene.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_scene.py"), 27),
        # W5 third ground batch (2026-09-23, contract G23-G26): build-out (BOM CSV byte for byte, torque
        # tubes, multi-pad grading, roads), shade (sim, annual, compare, explain) and reports (fence audit,
        # mesh diff, civil vegetation and fence mesh, optimal spacing). Floors MEASURED on the first green run.
        Suite("server-solar-ground-buildout", "server tests/test_solar_ground_buildout.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_buildout.py"), 28),
        Suite("server-solar-ground-shade", "server tests/test_solar_ground_shade.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_shade.py"), 34),
        Suite("server-solar-ground-reports", "server tests/test_solar_ground_reports.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_reports.py"), 71),
        # W5 rooftop chain (2026-09-23, contract G27): server/solar_rooftop_chain.py (string flip and
        # swap, the frame-group operations, the export settings, StringData.json byte for byte, the
        # string rebuild). Every input is authored in the file or is the committed rooftop intake
        # (docs/parity/evidence/rooftop/chain/intake.json), so the floor is the exact count on every
        # runner. COUNTED from the collected cases: 48 tests + 41 more parametrizations = 89.
        Suite("server-solar-rooftop-chain", "server tests/test_solar_rooftop_chain.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_rooftop_chain.py"), 89),
        # 88 + 3 opt-in history lookup rows (sf-w4-solaredge-tracking-read-b: e, f, g) = 91, plus 31
        # opt-in physical head rows (sf-w4-landxml-terrain-read: h to p) and 12 store fault rows = 134.
        Suite("server-solar-local-read", "server tests/test_solar_local_read.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_local_read.py"), 134),
        Suite("server-solar-artifacts", "server tests/test_solar_artifacts.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_artifacts.py"), 99),
        Suite("server-solar-tool-select-by-zone", "server tests/test_solar_tool_select_by_zone.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_select_by_zone.py"), 26),
        Suite("server-solar-tool-nec-ampacity-correction", "server tests/test_solar_tool_nec_ampacity_correction.py", "pytest", SERVER, _py_pytest("tests/test_solar_tool_nec_ampacity_correction.py"), 39),
        Suite("server-solar-tool-nec-ac-voltage-drop", "server tests/test_solar_tool_nec_ac_voltage_drop.py", "pytest", SERVER, _py_pytest("tests/test_solar_tool_nec_ac_voltage_drop.py"), 34),
        Suite("server-solar-tool-nec-conduit-fill", "server tests/test_solar_tool_nec_conduit_fill.py", "pytest", SERVER, _py_pytest("tests/test_solar_tool_nec_conduit_fill.py"), 43),
        Suite("server-solar-tool-nec-feeder-ocpd", "server tests/test_solar_tool_nec_feeder_ocpd.py", "pytest", SERVER, _py_pytest("tests/test_solar_tool_nec_feeder_ocpd.py"), 50),
        # W5 PVcase solve (2026-09-23, contract G33): server/solar_pvcase_solve.py, the literal port of
        # LEAFPVCASESOLVE (the input builder, PvcaseSolver.Solve with DefaultPanelsPerString and the
        # zero L2 case, the handle map and the matrix write-back). Inputs are authored in the file
        # plus the committed intake, so the floor is the exact count on every runner. MEASURED:
        # 26 tests + 32 more parametrizations = 58 passed.
        Suite("server-solar-pvcase-solve", "server tests/test_solar_pvcase_solve.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_pvcase_solve.py"), 58),
        Suite("server-solar-pvcase-graph", "server tests/test_solar_pvcase_graph.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_pvcase_graph.py"), 18),
        Suite("server-solar-pvcase-outputs", "server tests/test_solar_pvcase_outputs.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_pvcase_outputs.py"), 8),
        Suite("server-solar-tool-pvcase-convert", "server tests/test_solar_tool_pvcase_convert.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_pvcase_convert.py"), 30),
        Suite("server-solar-pvcase-admission", "server tests/test_solar_pvcase_admission.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_pvcase_admission.py"), 8),
        Suite(
            "server-solar-pvcase-conversion",
            "server tests/test_solar_pvcase_conversion.py",
            "pytest",
            SERVER,
            _py_pytest("tests/test_solar_pvcase_conversion.py"),
            36,
        ),
        Suite("server-solar-registry", "server tests/test_solar_registry.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_registry.py"), 120),
        # solar-homeruns-local: 30 cases for the builtin and the local graph commit rail.
        Suite("server-solar-tool-homeruns", "server tests/test_solar_tool_solar_homeruns.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_tool_solar_homeruns.py"), 30),
        # MEASURED floor pending planner verification: 64 parametrized cases.
        Suite("server-solar-tool-panels-from-drawing", "server tests/test_solar_tool_solar_panels_from_drawing.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_solar_panels_from_drawing.py"), 64),
        Suite("server-solar-branch-import", "server Branch design graph derivation and local commit",
              "pytest", SERVER, _py_pytest("tests/test_solar_branch_import.py",
                                          "tests/test_solar_tool_solar_import_branch_design.py"), 28),
        Suite("server-w22c2-block-panels", "server tests/test_w22c2_block_panels.py",
              "pytest", SERVER, _py_pytest("tests/test_w22c2_block_panels.py"), 24),
        Suite("server-solar-tool-solar-schedule", "server tests/test_solar_tool_solar_schedule.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_tool_solar_schedule.py"), 39),
        # sf-solar-w1-route-consumers: W1 homeruns, schedule and readiness keep feeders, trenches and
        # pathways and judge only the homerun subset. COUNTED: 18 test functions + 23 additional parametrizations = 41.
        Suite("server-solar-w1-route-consumers", "server tests/test_solar_w1_route_consumers.py", "pytest",
              SERVER, _py_pytest("tests/test_solar_w1_route_consumers.py"), 41),
        # solar-size-strings through the local graph commit rail with a recorded String Sizer and a
        # fake grant, plus saved global length confirmation without cloud sizing.
        # Measured baseline: 40 passed; eight manual cases raise the required total to 48.
        Suite("server-solar-tool-solar-size-strings", "server tests/test_solar_tool_solar_size_strings.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_solar_size_strings.py"), 48),
        # W2 registration (2026-09-28, studio-finish solar-parity-010): seven W2 parity builtins
        # as registry local-graph-commit declarations. COUNTED from the collected cases:
        # 13 tests + 8 more parametrizations = 21 (the solar-string-conductors row joined TOOLS).
        Suite("server-solar-w2-registration", "server tests/test_solar_w2_registration.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_w2_registration.py"), 21),
        # Explicit per-string conductor choices (2026-09-29): the producer homerun routing needs.
        Suite("server-solar-tool-solar-string-conductors", "server tests/test_solar_tool_solar_string_conductors.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_solar_string_conductors.py"), 30),
        # String flip and swap over the W1 graph (2026-09-29, sf-w2-string-edit): the rooftop-chain kernels
        # behind position-surrogate mapping. Inputs are authored in the file, so the floor is the exact
        # count on every runner. COUNTED: 22 tests + 44 more parametrizations = 66.
        Suite("server-solar-tool-solar-string-edits", "server tests/test_solar_tool_solar_string_edits.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_solar_string_edits.py"), 66),
        # String rebuild and string data over the W1 graph (2026-09-29, sf-w2-string-rebuild-data): two
        # local-graph-read tools over the rooftop-chain kernels; string data writes StringData.json as a
        # revision-bound artifact. Inputs are authored in the file, so the floor is the exact count on
        # every runner. COUNTED: 15 tests + 43 more parametrizations = 58.
        Suite("server-solar-tool-solar-string-reports", "server tests/test_solar_tool_solar_string_reports.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_solar_string_reports.py"), 58),
        # String multi-add over the W1 graph (2026-09-29, sf-w2-string-multi-add): the MULTISTRING
        # combination cuts the caller's ordered panels into strings. Inputs are authored in the file,
        # so the floor is the exact count on every runner. COUNTED: 21 tests + 38 more parametrizations = 59.
        Suite("server-solar-tool-solar-string-multi-add", "server tests/test_solar_tool_solar_string_multi_add.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_solar_string_multi_add.py"), 59),
        # String midpoint connection over the W1 graph (2026-09-30, sf-w2-string-midpoint): LEAFSTRINGMID as one
        # local-graph-commit over server/solar_batch2_simple.string_midpoint_rows, receipt m1 replayed. Inputs
        # are authored in the file or are committed evidence, so the floor is the exact count on every runner.
        # COUNTED: 20 tests + 38 more parametrizations = 58.
        Suite("server-solar-tool-solar-string-midpoint", "server tests/test_solar_tool_solar_string_midpoint.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_solar_string_midpoint.py"), 58),
        # Manual trench over the design graph (2026-10-01, sf-w3-trench-routing-manual): LEAFTRENCH between two
        # picked points as one local-graph-commit, routed in drawing units by solar_inverter_outputs.route_path
        # with the R27 metric options; reroute stales the routes riding the trench and their schedules. Inputs
        # are authored in the file or are committed evidence, so the floor is the exact count on every runner.
        # COUNTED: 20 tests + 25 more parametrizations = 45 (36 + 3 obstacle angles + 2 segment caps + 4 exceptions).
        Suite("server-solar-tool-solar-trench-manual", "server tests/test_solar_tool_solar_trench_manual.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_solar_trench_manual.py"), 45),
        # Auto-fill registry and persisted plan round trips: 17 tests + 50 more parametrizations = 67.
        Suite("server-solar-tool-solar-autofill", "server tests/test_solar_tool_solar_autofill.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_solar_autofill.py"), 67),
        # Auto-fill plan preview (2026-09-29, sf-w2-autofill-plan): the solver's plan from the persisted graph, proven against solar-autofill. COUNTED: 38 tests + 73 more parametrizations = 111.
        Suite("server-solar-tool-solar-autofill-plan", "server tests/test_solar_tool_solar_autofill_plan.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_solar_autofill_plan.py"), 111),
        # Elevation zones over the W1 graph (2026-09-29, sf-w2-zone-metadata): one local-graph-commit tool
        # for ZONEHEIGHT and the two zone assigns over server/solar_batch2_simple.py, the z1, z2 and z3
        # receipts replayed. Inputs are authored in the file, so the floor is the exact count on every
        # runner. COUNTED: 17 tests + 51 more parametrizations = 68.
        Suite("server-solar-tool-solar-elevation-zones", "server tests/test_solar_tool_solar_elevation_zones.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_solar_elevation_zones.py"), 68),
        # Design presets (2026-09-29, sf-w2-design-presets): LEAFPROFILE Create, Swap and Delete as a
        # local-graph-commit and List as a local-graph-read over the drawing-owned store in graph extra;
        # the recorded f1 to f5 parity chain replayed row for row. Inputs are authored in the file or are
        # committed evidence, so the floor is the exact count on every runner. COUNTED: 145.
        Suite("server-solar-tool-design-presets", "server tests/test_solar_tool_design_presets.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_design_presets.py"), 145),
        # Design presets applied to the drawing (2026-09-30, sf-w2-design-presets-apply): the plugin's
        # SyncFromGlobalSettings rule from the preset settings onto graph["settings"] after every preset
        # commit, and the three layer names read back before one. Inputs are authored in the file or are
        # committed evidence, so the floor is the exact count on every runner. COUNTED: 22.
        Suite("server-solar-tool-design-presets-apply", "server tests/test_solar_tool_design_presets_apply.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_design_presets_apply.py"), 22),
        # Design presets and the installation design (2026-10-01, sf-w2-design-presets-installation):
        # a preset of the other design is written to a drawing with no frame through the project-change
        # rule and refused on one with frames (DESIGN_PRESET_INSTALLATION_POPULATED); the design is read
        # back before every commit. Inputs are authored in the file or are committed evidence, so the
        # floor is the exact count on every runner. COUNTED: 13 unparametrized tests + 9 resolution
        # cases + 8 refusal cases + 3 project-change refusal cases = 33.
        Suite("server-solar-tool-design-presets-installation",
              "server tests/test_solar_tool_design_presets_installation.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_design_presets_installation.py"), 33),
        # Design presets and the L1/L2 mode (2026-10-01, sf-w2-design-presets-l2-mode): a preset of the
        # other mode retypes every inverter in the same commit (entering L2 mode, an unconnected string
        # inverter) and leaving L2 mode with a combiner box, a central inverter or an L1 to L2 link is
        # refused (DESIGN_PRESET_L2_EQUIPMENT_PRESENT); the mode is read back before every commit. Inputs
        # are authored in the file or are committed evidence, so the floor is the exact count on every
        # runner. COUNTED: 15 unparametrized tests + 6 refusal cases = 21.
        Suite("server-solar-tool-design-presets-l2-mode",
              "server tests/test_solar_tool_design_presets_l2_mode.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_design_presets_l2_mode.py"), 21),
        # solar-settings and the L1/L2 mode (2026-10-01, sf-w2-settings-l2-collectors): a boolean
        # use_l2_collectors edit that differs from the drawing's mode retypes every inverter in the same
        # commit by the design-preset rule, and leaving L2 mode with a combiner box, a central inverter
        # or an L1 to L2 link is refused (DESIGN_PRESET_L2_EQUIPMENT_PRESENT); every other request is
        # pinned to a table digest measured on main. Inputs are authored in the file or are committed
        # evidence, so the floor is the exact count on every runner. COUNTED: 14 unparametrized tests +
        # 6 refusal cases = 20.
        Suite("server-solar-tool-settings-l2-mode",
              "server tests/test_solar_tool_settings_l2_mode.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_settings_l2_mode.py"), 20),
        # A drawing-settings change stales the outputs built under the old settings (2026-09-30,
        # sf-solar-settings-invalidation): solar-settings and preset apply stale every homerun route and
        # schedule, so the export guard refuses them on a graph with no solve digest. Inputs are authored
        # in the file or are committed evidence, so the floor is the exact count on every runner.
        # COUNTED: 18 unparametrized tests + 11 material-field cases + 2 L2-flag refusal cases = 31.
        Suite("server-solar-settings-invalidation", "server tests/test_solar_settings_invalidation.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_settings_invalidation.py"), 31),
        # Guardrails as a W2 registry graph read (2026-09-29, sf-w2-presets-guardrails): the plugin's 14
        # rules on the stored graph plus the recorded g1/g2 rule set replayed through the tool's row path.
        # Inputs are authored in the file, so the floor is the exact count on every runner. PLANNED: 59.
        Suite("server-solar-tool-guardrails-read", "server tests/test_solar_tool_guardrails_read.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_guardrails_read.py"), 59),
        # String assignment through the electrical bridge (2026-09-30, sf-w2-string-assignment): AssignStrings'
        # pattern matcher as a local-graph-commit tool, the i2 receipt replayed and the result shown to be the
        # i3 intake. Inputs are authored in the file or are committed evidence, so the floor is the exact count
        # on every runner. COUNTED: 28 tests + 32 more parametrizations = 60.
        Suite("server-solar-tool-solar-assign-strings", "server tests/test_solar_tool_solar_assign_strings.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_solar_assign_strings.py"), 60),
        # String colours through the electrical bridge (2026-09-30, sf-w2-color-strings): LEAFCOLORSTRINGS as a
        # local-graph-read tool, the i3 receipt replayed on the published i2 graph. Inputs are authored in the
        # file or are committed evidence, so the floor is the exact count on every runner.
        # COUNTED: 14 tests + 25 more parametrizations = 39 (38 + 1 duplicate-row refusal).
        Suite("server-solar-tool-color-strings", "server tests/test_solar_tool_color_strings.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_color_strings.py"), 39),
        # Electrical schedules as a W2 registry graph read (2026-09-30, sf-w2-electrical-output): the plugin's
        # InsertSchedules tables over the bridged graph, written as ElectricalSchedules.json; the recorded i7
        # design rebuilt as a graph reproduces the i8 receipt. Inputs are authored in the file or read from
        # committed evidence, so the floor is the exact count on every runner. COUNTED: 20 tests + 36 more
        # parametrizations = 56. sf-w2-electrical-output-feeders adds the feeder schedule rows (C10 and the
        # recorded i7 feeders): 24 tests + 40 more parametrizations = 64.
        Suite("server-solar-tool-electrical-schedules", "server tests/test_solar_tool_electrical_schedules.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_electrical_schedules.py"), 64),
        # Equipment move through the route bridge (2026-09-30, sf-w2-equipment-move): MOVEINV as a
        # local-graph-commit tool, the C4 combiner move persisted with its rerouted homeruns, feeders left in
        # place and staled. Inputs are authored in the file, so the floor is the exact count on every runner.
        # COUNTED: 21 tests + 42 more parametrizations = 63.
        Suite("server-solar-tool-equipment-move", "server tests/test_solar_tool_equipment_move.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_equipment_move.py"), 63),
        Suite("server-solar-tool-central-inverter-add", "server tests/test_solar_tool_central_inverter_add.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_central_inverter_add.py"), 52),
        # CableExport Export All as a W2 registry graph read (2026-10-01, sf-w2-electrical-output-workbook): the
        # plugin's workbook over the route-bridged graph, written as CableExport.xlsx; the recorded i8 design rebuilt
        # as a graph with its feeders reproduces the four sheets of the plugin's i9 workbook. Inputs are authored in
        # the file or read from committed evidence, so the floor is the exact count on every runner. COUNTED: 24
        # tests + 70 more parametrizations = 94; sf-xlsx-xml-chars adds 6 cases = 100.
        # Saved circuit revision comparison adds 19 cases, including the project read.
        Suite("server-solar-tool-cable-export", "Cable Export and saved circuit revision comparison",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_cable_export.py",
                                            "tests/test_solar_cable_revision_lengths.py",
                                            "tests/test_solar_cable_export_project_read.py"), 119),
        # LEAFCOMBINERAUTO as a tool (2026-10-01, sf-w2-combiners-tool): the drawing's recorded combiner intake
        # carried by source_intake, bound and placed by solar_combiner_graph, persisted in one commit (C5: 14
        # combiners, 346 homeruns, 14 feeders) with the rail's replay proof. Inputs are authored in the file and
        # nothing skips, so the floor is the exact count on every runner. COUNTED: 26 tests + 39 more
        # parametrizations = 65.
        Suite("server-solar-tool-combiners", "server tests/test_solar_tool_combiners.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_combiners.py"), 73),
        Suite("server-solar-tool-feeders", "server tests/test_solar_tool_solar_feeders.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_solar_feeders.py"), 33),
        Suite("server-solar-tool-feeders-ground", "server tests/test_solar_tool_solar_feeders_ground.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_solar_feeders_ground.py"), 33),
        # sf-w2-combiners-intake-producer: the combiner intake import (server/solar_combiner_intake_import.py
        # and POST /api/drawings/{id}/imports/combiner-intake in server/routers/drawings.py): the recorded
        # LEAFCOMBINERAUTO input bound to the head graph and stored on a new version, bounded before decode,
        # a closed refusal map, nothing written on refusal, and the combiners tool placing C5 from the
        # imported version. Hermetic and nothing skips: the floor is the exact count, 69.
        Suite("server-solar-combiner-intake-import", "server tests/test_solar_combiner_intake_import.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_combiner_intake_import.py"), 69),
        # sf-w2-combiner-intake-survives-saves: a browser CAD save (POST .../versions/edited and the dxf-sidecar
        # leg of POST .../versions/plan in server/routers/drawings.py) keeps the solar design graph, its digest,
        # the combiner intake and the panel-group outlines of the version it replaces, and refuses with nothing
        # written when that version cannot be read, fails its digest, or the carried intake passes the design
        # bound. Hermetic and nothing skips: the floor is the exact count, 23 (19 + 4 corrupt-byte cases).
        Suite("server-solar-design-survives-saves", "server tests/test_solar_design_survives_saves.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_design_survives_saves.py"), 23),
        # LEAFTRACKERSTOPANELGROUPS as a tool (2026-10-01, sf-w3-conversion-graph-tool): the drawing's Ground
        # physical head carried by the physical_state trusted input, converted into compact Ground frames that
        # replace any earlier conversion, published in one commit with the bound head-log entry; the replay proof
        # re-reads that entry. Inputs are authored in the file and nothing skips. COUNTED: 54.
        Suite("server-solar-tool-trackers-to-panel-groups", "server tests/test_solar_tool_trackers_to_panel_groups.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_trackers_to_panel_groups.py"), 54),
        # Equipment on a converted Ground design (2026-10-01, sf-w3-solve-equipment): compact Ground slot panels
        # are panels to string sizing, the equipment kernel and the equipment readiness chain, equal to the
        # expansion; conversion, sizing, strings and equipment commit through the rail with every proof accepted.
        # Inputs are authored in the file and nothing skips. COUNTED: 29.
        Suite("server-solar-ground-equipment", "server tests/test_solar_ground_equipment.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_equipment.py"), 29),
        # W20 Ground admission: 17 tools proven on the converted chain; COUNTED: 28.
        Suite("server-solar-ground-outlines", "server tests/test_solar_ground_outlines.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_outlines.py"), 79),
        Suite("server-solar-ground-admission", "server tests/test_solar_ground_admission.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_admission.py"), 28),
        Suite("server-solar-ground-string-readiness", "server tests/test_solar_ground_string_readiness.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_string_readiness.py"), 11),
        # W2 equipment intent: 10 plain cases + 2 compatible edits + 2 refusals + 6 validity cases
        # + 1 several-survivors ordering case = 21.
        Suite("server-w2-equipment-intent", "server tests/test_w2_equipment_intent.py",
              "pytest", SERVER, _py_pytest("tests/test_w2_equipment_intent.py"), 21),
        # W5 inverter family (2026-09-24, contract G35): the shared state and delta module and the
        # device, string and output engines (literal ports of the plugin's inverter commands). Inputs
        # are authored in each file, so each floor is the exact count on every runner. MEASURED.
        Suite("server-solar-inverter-state", "server tests/test_solar_inverter_state.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_inverter_state.py"), 21),
        Suite("server-solar-inverter-devices", "server tests/test_solar_inverter_devices.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_inverter_devices.py"), 24),
        Suite("server-solar-inverter-strings", "server tests/test_solar_inverter_strings.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_inverter_strings.py"), 16),
        Suite("server-solar-inverter-outputs", "server tests/test_solar_inverter_outputs.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_inverter_outputs.py"), 63),  # sf-xlsx-xml-chars: 61 measured + 2 iterator cases = 63.
        Suite("server-solar-inverter-cabling", "server tests/test_solar_inverter_cabling.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_inverter_cabling.py"), 22),
        Suite("server-solar-inverter-combiner", "server tests/test_solar_inverter_combiner.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_inverter_combiner.py"), 27),
        # W5 batch 2 (2026-09-24, contract G36): zone height, the shade reports, frame information and
        # deep search status (server/solar_batch2_simple.py); the guardrails' 14 rules, display order and
        # health banner in two list modes (server/solar_guardrails.py); the pile block mapper's save
        # (server/solar_pile_block_mapping.py). Every input is authored in the file, so each floor is the
        # exact collected count on every runner: 32 (11 + three zone-assign, three frame-park, four W4, nine sizer and two platform cases,
        # G36 addendum),
        # 10 + 5 parametrizations = 15, 8 + 8 = 16.
        Suite("server-solar-batch2-simple", "server tests/test_solar_batch2_simple.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_batch2_simple.py"), 33),
        # ImportSolarEdgePDF parity (2026-09-24): the PDF reader (pdfminer.six hooks reproducing PdfPig's raw
        # operators, paths and letters) and the SolarEdgePdfConverter port, both held to the plugin's golden dump by
        # committed digests over data/solaredge_1to1_demo.pdf. Hermetic, so each floor is the exact count: 21, 19.
        Suite("server-solar-solaredge-pdf", "server tests/test_solar_solaredge_pdf.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_solaredge_pdf.py"), 21),
        Suite("server-solar-solaredge-parse", "server tests/test_solar_solaredge_parse.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_solaredge_parse.py"), 19),
        Suite("server-solar-solaredge-import", "server tests/test_solar_solaredge_import.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_solaredge_import.py"), 11),
        Suite("server-solar-pvcase-sources", "server tests/test_solar_pvcase_sources.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_pvcase_sources.py"), 22),
        Suite("server-solar-import-sources", "server tests/test_solar_import_sources.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_import_sources.py"), 73),
        Suite("server-solar-solaredge-report", "server tests/test_solar_solaredge_report.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_solaredge_report.py"), 100),
        # sf-w4-solaredge-flow-proof: the floor is the exact count of seven HTTP chain tests.
        Suite("server-solar-solaredge-flow", "server tests/test_solar_solaredge_flow.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_solaredge_flow.py"), 7),
        # SolarEdge accept (2026-09-30, sf-w4-solaredge-accept): a stored report's import provenance and
        # tracking associations committed to graph extra through the solaredge_report trusted input; no
        # string, inverter or Solve state. Hermetic, so the floor is the exact count. COUNTED: 111.
        Suite("server-solar-tool-solaredge-accept", "server tests/test_solar_tool_solaredge_accept.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_solaredge_accept.py"), 111),
        # SolarEdge parse deadline (2026-09-30, sf-w4-solaredge-parse-deadline): the PDF parse runs in a child
        # process killed and reaped at a fixed 60 s deadline before its slot is released; named retryable
        # refusals; C14 output unchanged. Hermetic (no PostgreSQL, no skips): 37 + 9 decoder + 4 coverage cases. COUNTED: 50.
        Suite("server-solar-solaredge-parse-deadline", "server tests/test_solar_solaredge_parse_deadline.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_solaredge_parse_deadline.py"), 50),
        # SolarEdge tracking read (2026-09-30, sf-w4-solaredge-tracking-read): the accepted import record read
        # back with provenance, counts, a reference check and one bounded page; labels only, never electrical
        # state. Hermetic, so the floor is the exact count. COUNTED: 91, plus 4 for the binding to this
        # drawing's history (sf-w4-solaredge-tracking-read-b: 3 refusal cases + 1 own-history row) = 95.
        Suite("server-solar-tool-solaredge-tracking-read", "server tests/test_solar_tool_solaredge_tracking_read.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_solaredge_tracking_read.py"), 95),
        # Terrain read (sf-w4-landxml-terrain-read): the terrain stored on the drawing's physical head read
        # back through the catalog (grid summary, frame, source digest, preview standing), handed to the
        # builtin by the read adapter's opt-in physical head and re-read by index, with its chain, in the
        # terminal proof. Reads only. Hermetic and nothing skips: the floor is the exact count, 96.
        Suite("server-solar-tool-terrain-read", "server tests/test_solar_tool_terrain_read.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_terrain_read.py"), 96),
        Suite("server-solar-tool-physical-shade", "server tests/test_solar_tool_physical_shade.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tool_physical_shade.py"), 22),
        Suite("server-solar-tool-physical-export",
              "server physical export and saved estimate comparison",
              "pytest", SERVER,
              _py_pytest("tests/test_solar_tool_physical_export.py",
                         "tests/test_project_estimate_comparison.py"), 27),
        Suite("server-solar-guardrails", "server tests/test_solar_guardrails.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_guardrails.py"), 17),  # R31b: two intake/branch cases
        Suite("server-solar-pile-block-mapping", "server tests/test_solar_pile_block_mapping.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_pile_block_mapping.py"), 16),
        # W5 cabling studio (2026-09-24, contract G36): server/solar_lite_cabling.py, the plugin's lightweight
        # cabling engine in adopt mode. Every input is authored in the file: the floor is the exact count, 14.
        Suite("server-solar-lite-cabling", "server tests/test_solar_lite_cabling.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_lite_cabling.py"), 14),
        # W5 terrain d-steps (2026-09-23, contract G28): trench routing, the export preview, the
        # Yield zip byte for byte, and trackers to panel groups through the key-aware row reader.
        Suite("server-solar-ground-dsteps", "server tests/test_solar_ground_dsteps.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_dsteps.py"), 31),
        # sf-w3-conversion evidence slice: the panel geometry LEAFTRACKERSTOPANELGROUPS writes, frozen on
        # the committed b18 terrain state, and panel-groups readiness on a Ground project. Every input is
        # committed or authored in the file and nothing skips: the floor is the exact count, 22.
        Suite("server-solar-ground-conversion-evidence", "server tests/test_solar_ground_conversion_evidence.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_conversion_evidence.py"), 44),
        # sf-w5-physical-state: the Ground physical state serialized and reopened unchanged through the artifact
        # store (C17 to C23 on the committed generate and terrain intakes and parity receipts). Hermetic and
        # nothing skips: COUNTED floor is the exact count, 110.
        Suite("server-solar-physical-state", "server tests/test_solar_physical_state.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_physical_state.py"), 110),
        # sf-w5-physical-state-head: bounded physical-head discovery (a binary search over the per-drawing head
        # log, at most 13 log reads) and optimistic parent publication on the store's atomic create. Hermetic and
        # nothing skips: the floor is the exact count, 57.
        Suite("server-solar-physical-head", "server tests/test_solar_physical_head.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_physical_head.py"), 57),
        # sf-w4-landxml-import: the typed LandXML terrain intake (server/solar_landxml_import.py): bounded
        # upload, units and CRS read from the file and declared by the caller, the plugin's N E Z reader and
        # IDW grid, the source stored and the grid published on the physical head. Hermetic and nothing
        # skips: the floor is the exact count, 116 (including 15 declaration reader-agreement cases
        # and three text-comparison and linear-time regression cases).
        Suite("server-solar-landxml-import", "server tests/test_solar_landxml_import.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_landxml_import.py"), 116),
        # sf-w4-landxml-import-surface: the LandXML terrain upload route (POST
        # /api/drawings/{id}/imports/landxml in server/routers/drawings.py): bounded before decode,
        # a closed refusal map, nothing written on refusal, the stored terrain reopened unchanged.
        # Hermetic and nothing skips: the floor is the exact count, 79.
        Suite("server-solar-landxml-route", "server tests/test_solar_landxml_route.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_landxml_route.py"), 79),
        # sf-w5-terrain-route: tenant-scoped reads and head-bound mesh, slope and clear previews,
        # bounded JSON bodies, closed refusals and twin-store adapter parity.
        # Hermetic and nothing skips: the floor is the exact count, 37.
        Suite("server-solar-terrain-route", "server tests/test_solar_terrain_route.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_terrain_route.py"), 38),
        Suite("server-solar-civil-operations", "server tests/test_solar_civil_operations.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_civil_operations.py"), 15),
        Suite("server-solar-civil-route", "server tests/test_solar_civil_route.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_civil_route.py"), 13),
        # The floor is the exact count of one HTTP chain test.
        Suite("server-solar-ground-physical-admission", "server tests/test_solar_ground_physical_admission.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_physical_admission.py"), 1),
        # sf-w3-tracker-rows-route: bounded manual tracker row creation with drawing
        # checkout authorization and the closed tracker row refusal vocabulary.
        # Hermetic and nothing skips: the floor is the exact count, 40.
        Suite("server-solar-tracker-rows-route",
              "server tests/test_solar_tracker_rows_route.py",
              "pytest", SERVER,
              _py_pytest("tests/test_solar_tracker_rows_route.py"), 40),
        # sf-w5-terrain: Ground terrain operations over the reopened physical state
        # (server/solar_ground_terrain_adapter.py): the frozen frame, units and current-state selection,
        # the slope mesh and the tracker slope check and clear published as preview children of the
        # physical head, and the t2, t6 and t7 parity receipts reproduced through the head. Hermetic and
        # nothing skips: the floor is the exact count, 80.
        Suite("server-solar-ground-terrain-adapter", "server tests/test_solar_ground_terrain_adapter.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_terrain_adapter.py"), 94),
        # sf-w5-frames-piles: native Ground frame and pile operations (server/solar_frames_piles.py) over the
        # drawing's current physical head: generate, collision, piling on the stored terrain, pile length window,
        # each published as a child state and reopened unchanged (preview), and every result and the read
        # report whether the stored frame elevations and piles still match the current grid. Hermetic and
        # nothing skips: the floor is the exact count, 106.
        Suite("server-solar-frames-piles", "server tests/test_solar_frames_piles.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_frames_piles.py"), 111),
        # sf-w3-tracker-rows-domain: explicit manual tracker rows created once on the drawing's physical
        # head (server/solar_tracker_rows.py), converted end to end by the Ground conversion kernel.
        # Hermetic and nothing skips: the floor is the exact count, 38.
        Suite("server-solar-tracker-rows", "server tests/test_solar_tracker_rows.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_tracker_rows.py"), 38),
        # W5 dialog batch (2026-09-23, contract G30): server/solar_ground_dialogs.py (the shading
        # object form and PlaceTree, the project-area manager's Add Area and OK, the pile-template
        # manager's "+" and OK with the store file byte for byte). Every input is authored in the
        # file or is the committed pile-template BEFORE store, so the floor is the exact count on
        # every runner. COUNTED from the collected cases: 33 tests + 41 more parametrizations = 74.
        Suite("server-solar-ground-dialogs", "server tests/test_solar_ground_dialogs.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_ground_dialogs.py"), 74),
        # W5 design profiles (2026-09-23, contract G32): server/solar_design_profiles.py, the literal
        # port of LEAFPROFILE and the profile manager (prefixes, the active-profile rules on create,
        # swap and delete, the record's shape and version). Every input is authored in the file or is
        # the committed settings snapshot (docs/parity/evidence/ground/generate/profile-settings.json),
        # so the floor is the exact count on every runner. COUNTED from the collected cases:
        # 31 tests + 4 more parametrizations = 35.
        Suite("server-solar-design-profiles", "server tests/test_solar_design_profiles.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_design_profiles.py"), 35),
        Suite("tools-x12-offline", "X12 CAD standards evidence comparisons",
              "pytest", REPO, [
                  # Load stdlib before pytest adds the repo root (which has platform/).
                  sys.executable, "-P", "-m", "pytest", "-o", "pythonpath=.",
                  Path("tools", "xbench", "tests", "test_x12_layers.py").as_posix(),
                  Path("tools", "xbench", "tests", "test_x12_text_styles.py").as_posix(),
                  Path("tools", "xbench", "tests", "test_x12_title_blocks.py").as_posix(),
                  Path("tools", "xbench", "tests", "test_x12_plot_styles.py").as_posix(),
                  Path("tools", "xbench", "tests", "test_x12_entity_counts.py").as_posix(),
                  "-q", "--color=no", "-r", "s", "-p", "no:cacheprovider",
              ], 34),
        Suite("server-x07-offline", "server X07 isolated role and customer profile checks",
              "pytest", SERVER, _py_pytest("tests/test_solar_drawing_roles.py") + [
                  "tests/test_x07_role_selection.py",
                  "tests/test_x07_customer_profile_store.py", "tests/test_x07_role_discovery_failures.py",
                  "tests/test_x07_tracker_profile.py", "tests/test_x07_profile_compatibility.py", "tests/test_x07_profile_concurrency.py",
                  "tests/test_x07_profile_storage_failures.py", "tests/test_x07_profile_json_roundtrip.py",
                  "tests/test_x07_workflow_recovery.py", "tests/test_x07_workflow_scope_matrix.py",
                  "tests/test_x07_selection_metamorphic.py", "tests/test_x07_adapter_snapshot_isolation.py",
                  "tests/test_x07_adapter_payload_failures.py", "tests/test_x07_process_restart_durability.py",
                  "tests/test_x07_selection_duplicate_identity.py", "tests/test_x07_profile_schema_evolution.py",
                  "tests/test_x07_profile_crash_atomicity.py", "tests/test_x07_role_label_collisions.py",
                  "tests/test_x07_selection_numeric_limits.py", "tests/test_x07_schema_init_races.py",
                  "tests/test_x07_schema_semantic_tampering.py", "tests/test_x07_role_json_size_boundaries.py",
                  "tests/test_x07_profile_sqlite_full.py", "tests/test_x07_profile_backup_restore.py",
                  "tests/test_x07_scope_key_collisions.py", "tests/test_x07_drawing_revision_replay.py",
                  "tests/test_x07_persisted_payload_corruption.py", "tests/test_x07_profile_readonly_store.py",
                  "tests/test_x07_optional_role_compatibility.py", "tests/test_x07_confirmation_receipt_loss.py",
                  "tests/test_x07_wal_reader_writer.py", "tests/test_x07_intake_budgets.py",
                  "tests/test_x07_persisted_pin_corruption.py",
                  "tests/test_x07_receipt_commit_gap.py", "tests/test_x07_receipt_retry_races.py",
                  "tests/test_x07_receipt_journal_corruption.py",
                  "tests/test_x07_receipt_restore_divergence.py", "tests/test_x07_receipt_readonly_replay.py",
                  "tests/test_x07_receipt_request_identity.py",
                  "tests/test_x07_receipt_sqlite_full.py", "tests/test_x07_receipt_schema_init_races.py",
                  "tests/test_x07_store_path_aliasing.py", "tests/test_x07_offline_acceptance_report.py",
                  "tests/test_x07_source_receipts.py", "tests/test_x07_receipt_scope_namespace.py",
                  "tests/test_x07_receipt_lock_recovery.py", "tests/test_x07_wal_checkpoint_interruption.py",
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_report_step_identity.py").as_posix(),
                  "tests/test_x07_report_cli_integrity.py", "tests/test_x07_report_output_aliases.py",
                  "tests/test_x07_selection_reflection_oracle.py", "tests/test_x07_store_vacuum_retention.py",
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_report_encoding_failures.py").as_posix(),
                  "tests/test_x07_report_json_budgets.py", "tests/test_x07_backup_active_transaction.py",
                  "tests/test_x07_selection_scale_oracle.py",
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_report_concurrent_publish.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_report_numeric_tokens.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_report_error_disclosure.py").as_posix(),
                  "tests/test_x07_selection_partition_oracle.py", "tests/test_x07_discovery_order_oracle.py",
                  "tests/test_x07_receipt_same_scope_tampering.py", "tests/test_x07_hot_journal_recovery.py",
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_report_path_identity.py").as_posix(),
                  "tests/test_x07_store_interrupt_rollback.py", "tests/test_x07_report_proof_budget.py",
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_report_proof_order.py").as_posix(),
                  "tests/test_x07_receipt_trigger_tampering.py", "tests/test_x07_commit_authorizer_refusal.py",
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_report_link_retarget.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_report_receipt_mutation.py").as_posix(),
                  "tests/test_x07_receipt_wal_snapshot.py",
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_source_inventory_closure.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_report_failure_truth_table.py").as_posix(),
                  "tests/test_x07_discovery_selection_agreement.py", "tests/test_x07_store_outer_transaction.py",
                  "tests/test_x07_receipt_commit_authorizer.py", "tests/test_x07_model_based_histories.py",
                  "tests/test_x07_sqlite_length_limits.py", "tests/test_x07_store_query_order.py",
                  "tests/test_x07_receipt_schema_authorizer.py",
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_report_closed_stdout.py").as_posix(),
                  "tests/test_x07_receipt_backup_pending.py", "tests/test_x07_selection_nested_windows.py",
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_report_special_files.py").as_posix(),
                  "tests/test_x07_store_generation_swap.py", "tests/test_x07_store_io_errors.py",
                  "tests/test_x07_embedded_nul_keys.py",
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_history_reducer.py").as_posix(),
                  "tests/test_x07_store_foreign_key_modes.py", "tests/test_x07_schema_column_limits.py",
                  "tests/test_x07_sqlite_read_uncommitted.py", "tests/test_x07_connection_row_factories.py",
                  "tests/test_x07_sqlite_variable_limits.py",
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_profile_version_diff.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_reducer_oracle_failures.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_reducer_minimality.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_version_diff_metamorphic.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_version_diff_cli_failures.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_reducer_numeric_identity.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_reducer_repeated_commands.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_reducer_publication.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_reducer_special_files.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_version_diff_closed_stdout.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_reducer_closed_stdout.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_reducer_concurrent_publish.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_reducer_hashseed_replay.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_version_diff_wal_snapshot.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_version_diff_unicode_labels.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_reducer_oracle_mutation.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_reducer_input_snapshot.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_reducer_publish_crash.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_version_diff_reconstruction.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_version_diff_hashseed.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_version_diff_path_failures.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_reducer_windows_metadata.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_reducer_output_aliases.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_reducer_encoding_failures.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_version_diff_interrupt.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_profile_history_audit.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_wal_snapshot.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_row_limits.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_query_failures.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_order_invariance.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_pin_types.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_scope_noninterference.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_payload_blindness.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_cli_arguments.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_closed_stdout.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_workflow_journey.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_version_types.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_hashseed.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_schema_failures.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_path_failures.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_backup_restore.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_diff_consistency.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_lock_recovery.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_connection_policy.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_special_files.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_scope_key_identity.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_gap_output_budget.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_no_write_authorizer.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_profile_change_impact.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_history_audit.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_outer_transaction.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_shadow_tables.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_measurements.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_impact_pin_value_oracle.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_impact_wal_snapshot.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_foreign_budget.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_json_budgets.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_interrupt.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_duplicate_keys.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_restore_generations.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_cross_store_snapshot.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_impact_foreign_noninterference.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_impact_query_interrupt.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_audit_composed_histories.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_lock_recovery.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_outer_transactions.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_shadow_tables.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_hashseed.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_impact_row_boundaries.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_impact_receipt_audit_perf.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_connection_policy.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_row_boundaries.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_closed_stdout.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_cli_arguments.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_no_write_authorizer.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_encoding.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_tool_cli_arguments.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_impact_lock_recovery.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_impact_outer_transactions.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_impact_shadow_tables.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_numeric_identity.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_query_order.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_impact_receipt_resource_soak.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_schema_failures.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_path_failures.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_special_files.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_scope_key_identity.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_query_plan.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_jsx_journey.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_total_bytes.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_sqlite_limits.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_physical_corruption.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_wal_sidecars.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_schema_drift.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_stdout_encoding.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_file_swap.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_hot_journal.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_storage_classes.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_receipt_audit_output_budget.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_impact_schema_drift.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_jsx_failure_capsule.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_source_revalidation.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_early_parent_exit.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_stream_caps.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_preflight_failures.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_output_race.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_replay_guide.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_publication_failures.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_stream_encoding.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_check_confinement.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_numeric_arguments.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_measurements.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_bridge_worker_imports.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_interrupt_cleanup.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_reader_failures.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_closed_stdout.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_concurrent_isolation.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_publication_crash.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_working_directory.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_consumer_json.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_consumer_budgets.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_consumer_integrity.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_consumer_schema.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_consumer_paths.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_consumer_encoding.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_consumer_file_swap.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_consumer_growth.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_consumer_io_failures.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_consumer_source.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_consumer_perf.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_capsule_consumer_portability.py").as_posix(),
                  (Path("..") / "tools" / "xbench" / "tests" / "test_x07_role_product_journeys.py").as_posix()], 432,
              allowed_skip_reasons=(r"X07 actual JSX dependency set unavailable on this host; Node-prepared replay required",)),
        # W5 Rooftop workflow flow (2026-09-24, contracts G34/G34a/G34b): server/solar_workflow_flow.py,
        # the pure progression engine (every step's CanAdvance and HasDrawingPrerequisites, the L1/L2
        # gates on the host's setting, AdvanceStep, GoBack and NavigateToStep Stale marking over the
        # in-memory and state-file status layers, BTHost's palette_set_step, the ValidateDrawingState
        # reopen cascade), over hand-made intakes and the committed docs/parity/evidence/rooftop/flow
        # drawings, so the floor is the exact count on every runner. COUNTED from the collected cases:
        # 56 tests + 122 more parametrizations = 178.
        Suite("server-solar-workflow-flow", "server tests/test_solar_workflow_flow.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_workflow_flow.py"), 178),
        # S33 KML and LandXML ports (2026-09-23): server/solar_geo_formats.py, the
        # literal port of KmlBoundaryExporter (with every format branch
        # LEAFKMLEXPORTFMTDEMO exercises), KmlBoundaryParser, TerrainExporter's
        # LandXML writer with its Fixed and Delaunay triangulations, and
        # TerrainImporter.ParseLandXmlPoints plus LandXmlImporter. Three layers:
        # all eighteen licensed files in the committed DEMO captures
        # (docs/parity/evidence/probes/demo-probes-20260923) reproduced by
        # COMPUTING them, whole and CSV row by row; the writer and reader branches;
        # and hostile XML (DTDs, entities, depth and size bounds) refused at every
        # entry point. Floor MEASURED at 160 on the first green run (2026-09-23,
        # 1.1 s).
        Suite("server-solar-geo-formats", "server tests/test_solar_geo_formats.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_geo_formats.py"), 160),
        # S31 XLSX codec (2026-09-22): server/solar_xlsx.py, a small standard-library
        # reader and writer (zipfile plus xml.etree only, NO openpyxl, because this
        # repo declares no such dependency). Covers the round trip, the four
        # committed licensed workbooks read back cell for cell, shared-string and
        # inline-string resolution, numeric versus text cells, sheet order, and the
        # bounds that make a hostile workbook a refusal rather than an allocation:
        # file size, entry count, cells per sheet, plus the malformed and
        # zip-bomb-shaped documents refused outright. Hermetic (no fixture beyond
        # the committed capture, no network), so the floor is the exact count on
        # every runner. Floor MEASURED at 114 on the first green run (2026-09-22,
        # 1.1 s). sf-xlsx-xml-chars: COUNTED 129.
        Suite("server-solar-xlsx", "server tests/test_solar_xlsx.py",
              "pytest", SERVER, _py_pytest("tests/test_solar_xlsx.py"), 129),
        Suite("server-w1-sizing-groups", "server tests/test_w1_sizing_groups.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_sizing_groups.py"), 52),
        # sf-solar-project-readiness: project setup, sizing invalidation, and ZIP binding.
        Suite("server-w1-project-settings", "server tests/test_w1_project_settings.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_project_settings.py"), 57),
        # sf-solar-module-power: confirmed module power, zone coverage, and frame refresh.
        Suite("server-w1-module-power", "server tests/test_w1_module_power.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_module_power.py"), 10),
        Suite("server-w1-rooftop-acceptance", "server tests/test_w1_rooftop_acceptance.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_rooftop_acceptance.py"), 6),
        Suite("server-w1-solar-interchange", "server tests/test_w1_solar_interchange.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_solar_interchange.py"), 19),
        Suite("server-w1-solve-commit", "server tests/test_w1_solve_commit.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_solve_commit.py"), 94),
        Suite("server-w1-bound-proposal", "server tests/test_w1_bound_proposal.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_bound_proposal.py"), 15),
        Suite("server-w1-commit-solve-adapter", "server tests/test_w1_commit_solve_adapter.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_commit_solve_adapter.py"), 50, uses_database=True,
              database_skip_reasons=(r"DATABASE_URL is required for PostgreSQL job tests",)),
        Suite("server-w1-solve-parity", "server tests/test_w1_solve_parity.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_solve_parity.py"), 11),
        Suite("server-w1-grid-split", "server tests/test_w1_grid_split.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_grid_split.py"), 34),
        Suite("server-w1-routes-schedule", "server tests/test_w1_routes_schedule.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_routes_schedule.py"), 21),
        Suite("server-w1-grid-restitch", "server tests/test_w1_grid_restitch.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_grid_restitch.py"), 18),
        Suite("server-w1-solve-split", "server tests/test_w1_solve_split.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_solve_split.py"), 35),
        Suite("server-w1-equipment", "server tests/test_w1_equipment.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_equipment.py"), 24),
        Suite("server-solar-tool-solar-assign-equipment", "server tests/test_solar_tool_solar_assign_equipment.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_tool_solar_assign_equipment.py"), 33),
        Suite("server-w1-catalog-gates", "server tests/test_w1_catalog_gates.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_catalog_gates.py"), 61),
        Suite("server-w1-solar-apply-plan", "server tests/test_w1_solar_apply_plan.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_solar_apply_plan.py"), 39),
        Suite("server-w1-local-graph-adapter", "server tests/test_w1_local_graph_adapter.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_local_graph_adapter.py"), 41),
        Suite("server-w1-local-graph-jobs", "server tests/test_w1_local_graph_jobs.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_local_graph_jobs.py"), 122),
        Suite("server-w1-local-graph-broker", "server tests/test_w1_local_graph_broker.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_local_graph_broker.py"), 51),
        Suite("server-w1-local-graph-rail", "server tests/test_w1_local_graph_rail.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_local_graph_rail.py"), 40),
        Suite("server-w1-graph-seed", "server tests/test_w1_graph_seed.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_graph_seed.py"), 85),
        Suite("server-w1-local-graph-seed", "server tests/test_w1_local_graph_seed.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_local_graph_seed.py"), 66),
        Suite("server-w1-seed-product-path", "server tests/test_w1_seed_product_path.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_seed_product_path.py"), 12),
        Suite("server-w1-authored-reports", "server tests/test_w1_authored_reports.py", "pytest", SERVER,
              _py_pytest("tests/test_w1_authored_reports.py"), 41),
        Suite("server-backbone", "server tests/test_backbone.py", "pytest", SERVER,
              _py_pytest("tests/test_backbone.py"), 15),
        Suite("server-campaigns", "server tests/test_campaigns_router.py", "pytest", SERVER,
              _py_pytest("tests/test_campaigns_router.py"), 8),
          Suite("server-campaign-release", "server tests/test_campaign_release_api.py", "pytest", SERVER,
                _py_pytest("tests/test_campaign_release_api.py"), 1),
          Suite("server-campaign-release-wiring", "server tests/test_campaign_release_wiring.py", "pytest", SERVER,
                _py_pytest("tests/test_campaign_release_wiring.py"), 8),
          Suite("server-campaign-release-worker", "server tests/test_campaign_release_worker.py", "pytest", SERVER,
                _py_pytest("tests/test_campaign_release_worker.py"), 26),
          Suite("server-campaign-acquisition", "server tests/test_campaign_acquisition_service.py", "pytest", SERVER,
                _py_pytest("tests/test_campaign_acquisition_service.py"), 22),
          Suite("server-campaign-transform", "server tests/test_campaign_transform_job.py", "pytest", SERVER,
                _py_pytest("tests/test_campaign_transform_job.py") + ["tests/test_campaign_execution_policy.py"], 30),
          Suite("server-native-preview-job", "server tests/test_native_preview_job.py", "pytest", SERVER,
                _py_pytest("tests/test_native_preview_job.py"), 41, uses_database=True,
                database_skip_reasons=(r"DATABASE_URL is required for PostgreSQL job tests",)),
          Suite("server-native-preview-remote", "server tests/test_native_preview_remote.py", "pytest", SERVER,
              _py_pytest("tests/test_native_preview_remote.py"), 137, uses_database=True,
                database_skip_reasons=(r"DATABASE_URL is required for PostgreSQL job tests",)),
          Suite("server-campaign-transform-admission", "server tests/test_campaign_transform_admission.py", "pytest", SERVER,
                _py_pytest("tests/test_campaign_transform_admission.py"), 12),
          Suite("server-campaign-web-release", "server tests/test_campaign_web_release.py", "pytest", SERVER,
                _py_pytest("tests/test_campaign_web_release.py"), 7),
          Suite("server-campaign-web-static", "server tests/test_campaign_web_tool_static.py", "pytest", SERVER,
                _py_pytest("tests/test_campaign_web_tool_static.py"), 1),
          Suite("server-campaign-web-producer", "server tests/test_campaign_web_tool_producer.py", "pytest", SERVER,
                _py_pytest("tests/test_campaign_web_tool_producer.py"), 1),
          Suite("server-campaign-conversation", "server tests/test_campaign_conversation.py", "pytest", SERVER,
                _py_pytest("tests/test_campaign_conversation.py"), 16),
        Suite("server-campaign-delivery", "server tests/test_campaign_delivery_service.py", "pytest", SERVER,
              _py_pytest("tests/test_campaign_delivery_service.py"), 1),
        Suite("server-campaign-dxf-inventory", "server tests/test_campaign_dxf_inventory.py", "pytest", SERVER,
              _py_pytest("tests/test_campaign_dxf_inventory.py"), 29),
        Suite("server-campaign-capability-resolver", "server tests/test_campaign_capability_resolver.py", "pytest", SERVER,
              _py_pytest("tests/test_campaign_capability_resolver.py"), 1),
        Suite("server-campaign-capability-job", "server tests/test_campaign_capability_job.py", "pytest", SERVER,
              _py_pytest("tests/test_campaign_capability_job.py"), 24),
        Suite("server-campaign-capability-job-access", "server tests/test_campaign_capability_job_access.py", "pytest", SERVER,
              _py_pytest("tests/test_campaign_capability_job_access.py"), 6),
        Suite("server-campaign-capability-api", "server tests/test_campaign_capability_api.py", "pytest", SERVER,
              _py_pytest("tests/test_campaign_capability_api.py"), 42),
        Suite("server-campaign-quota-state", "server tests/test_campaign_quota_state.py", "pytest", SERVER,
              _py_pytest("tests/test_campaign_quota_state.py"), 9),
        Suite("server-build-receipts", "server tests/test_build_receipts.py", "pytest", SERVER,
              _py_pytest("tests/test_build_receipts.py"), 9),
        Suite("server-project-repository-source", "server tests/test_project_repository_source.py", "pytest", SERVER,
              _py_pytest("tests/test_project_repository_source.py"), 8),
        Suite("server-dependency-health", "server tests/test_dependency_health.py", "pytest",
              SERVER, _py_pytest("tests/test_dependency_health.py") +
              ["tests/test_solar_worker_coverage.py", "tests/test_solar_worker_refusal_wire.py",
               "tests/test_leaf_cloud_grants_m2m.py"], 20),
        Suite("server-auth", "server test_auth.py", "pytest", SERVER,
              _py_pytest("test_auth.py"), 14),
        Suite("server-auth-envelope", "server tests/test_auth_envelope.py", "pytest", SERVER,
              _py_pytest("tests/test_auth_envelope.py"), 7),
        Suite("server-demo-sessions", "server demo identity and dark route boundaries", "pytest",
              # LD1a's boundary matrix plus LD1d2's three W1 route contracts.
              SERVER, _py_pytest("tests/test_demo_sessions.py"), 271),
        Suite("server-investor-demo", "server staging investor identity and route boundaries", "pytest",
              SERVER, _py_pytest("tests/test_investor_demo.py"), 29),
        Suite("server-investor-demo-postgres", "server investor workspace provisioning and revocation", "pytest",
              SERVER, _py_pytest("tests/test_investor_demo_postgres.py"), 9, db_gated=True),
        Suite("server-demo-policy", "server local W1 demo execution policy", "pytest",
              SERVER, _py_pytest("tests/test_demo_policy.py"), 27),
        Suite("server-demo-sessions-postgres", "server durable demo mint races", "pytest",
              SERVER, _py_pytest("tests/test_demo_sessions_postgres.py"), 9,
              db_gated=True),
        Suite("server-demo-provisioning-postgres", "server atomic demo tenant provisioning", "pytest",
              SERVER, _py_pytest("tests/test_demo_provisioning_postgres.py"), 15,
              db_gated=True),
        Suite("server-demo-actor", "server verified demo actor scope", "pytest",
              SERVER, _py_pytest("tests/test_demo_actor.py"), 43),
        Suite("server-demo-actor-postgres", "server durable demo actor scope", "pytest",
              SERVER, _py_pytest("tests/test_demo_actor_postgres.py"), 31,
              uses_database=True, db_gated=True,
              database_skip_reasons=(r"PostgreSQL race test requires explicit DATABASE_URL",)),
        Suite("server-migration-fixture-sql", "server isolated migration fixture mapping", "pytest",
              SERVER, _py_pytest("tests/test_migration_fixture_sql.py"), 21),
        Suite("server-mcp-gateway-authority",
              "server tests/test_mcp_gateway_authority.py", "pytest", SERVER,
              _py_pytest("tests/test_mcp_gateway_authority.py"), 55),
        Suite("server-mcp-staging-probe",
              "server tests/test_mcp_staging_probe.py", "pytest", SERVER,
              _py_pytest("tests/test_mcp_staging_probe.py"), 24),
        Suite("server-probe-staging-async-job",
              "server tests/test_probe_staging_async_job.py", "pytest", SERVER,
              _py_pytest("tests/test_probe_staging_async_job.py"), 24),
        Suite("server-probe-conv-durable-restart",
              "server tests/test_probe_conv_durable_restart.py", "pytest", SERVER,
              _py_pytest("tests/test_probe_conv_durable_restart.py"), 16),
        Suite("server-mcp-tenant-registry",
              "server tests/test_tenant_mcp.py", "pytest", SERVER,
              _py_pytest("tests/test_tenant_mcp.py"), 33,
              allowed_skip_reasons=(r"Windows has no POSIX mode bits to assert on",)),
        Suite("server-dynamic-loader", "server test_dynamic_loader.py", "pytest", SERVER,
              _py_pytest("test_dynamic_loader.py"), 4),
        Suite("server-write-loop", "server tests/test_write_loop.py", "pytest", SERVER,
              _py_pytest("tests/test_write_loop.py"), 21),
        Suite("server-nl-router", "server tests/test_nl_router.py", "pytest", SERVER,
              _py_pytest("tests/test_nl_router.py"), 18, reset_authored=True),
        Suite("server-ui-wave", "server tests/test_ui_wave.py", "pytest", SERVER,
              _py_pytest("tests/test_ui_wave.py"), 9),
        Suite("server-wave2", "server tests/test_wave2.py", "pytest", SERVER,
              _py_pytest("tests/test_wave2.py"), 6,
              allowed_skip_reasons=(r"platform DB unreachable: .+",)),
        # Floor 13 is the count that EXECUTES on the CI runner. It is NOT the
        # collected count and NOT the local count. 19 tests collect in both
        # environments (19 `def test_` functions, zero parametrize). CI run
        # 30161760318 reported `got 19, 6 skipped`, so CI executes 13. This dev
        # host executes 18 with 1 skip (`platform DB unreachable: DATABASE_URL
        # is not set`), measured 2026-07-25 from server/ via `python -m pytest
        # tests/test_wave3.py -q --color=no -r s -p no:cacheprovider`.
        # The 5-test gap is INFERRED, not confirmed: CI's per-test skip list is
        # not in the job log. Exactly 5 tests carry @requires_tenant_repo, whose
        # repo (default C:/tmp/leaf-tenants/demo-tenant) is present here and
        # absent on a clean runner, which accounts for 1 DB + 5 tenant = 6.
        # `expected` is a MIN across environments because the gate must pass
        # where it runs, and CI is the binding environment. PR #178 raised this
        # to the local 18 and CI red-failed: `executed-count regression:
        # expected >= 18, got 13`. A local `(executed-count drift: expected 13)`
        # note is this host overshooting the CI floor and is correct, not stale.
        # server-wave2 above uses the same convention: pinned 6, CI executes 6.
        Suite("server-wave3", "server tests/test_wave3.py", "pytest", SERVER,
              _py_pytest("tests/test_wave3.py"), 13,
              allowed_skip_reasons=(
                  r"platform DB unreachable: .+",
                  r"tenant tool repo absent at .+ \(set LEAF_TENANT_REPO_SRC to one\)",
              )),
        Suite("server-wave4", "server tests/test_wave4.py", "pytest", SERVER,
              _py_pytest("tests/test_wave4.py"), 9),
        Suite("server-wave5", "server tests/test_wave5.py", "pytest", SERVER,
              _py_pytest("tests/test_wave5.py"), 21),
        # Card F-7 tripwire (mushy_fold vendor pin) — shipped with PR #474 but
        # never registered here, so it only ever ran by hand until this row.
        # Standardization slice 7b extended it in the same PR that gave it a
        # gate row for the first time.
        Suite("server-vendor", "server tests/test_mushy_fold_vendor_disposition.py",
              "pytest", SERVER,
              _py_pytest("tests/test_mushy_fold_vendor_disposition.py"), 4),
        # standardization slice 7b: the surface-config overlay fold + route.
        # 23 rows total; 3 skip via _symlink_or_skip with reason "symlink
        # unavailable on this host: ...", so a no-symlink host executes 20 and
        # a symlink-capable host executes 23. Floor is the no-symlink minimum
        # (20); the allowlist below lets those 3 skips pass the gate instead
        # of failing it on a host with no symlink privilege.
        Suite("server-surface-config", "server tests/test_surface_config.py", "pytest",
              SERVER, _py_pytest("tests/test_surface_config.py"), 20,
              allowed_skip_reasons=(r"symlink unavailable on this host: .+",)),
        Suite("server-grant-admin-authority", "server tests/test_grant_admin_authority.py",
              "pytest", SERVER, _py_pytest("tests/test_grant_admin_authority.py"), 9),
        Suite("server-admin-self-edit-phase4-docs", "server tests/test_admin_self_edit_phase4_docs.py",
              "pytest", SERVER, _py_pytest("tests/test_admin_self_edit_phase4_docs.py"), 3),
        Suite("server-microvm", "server tests/test_hardening_2c_microvm.py", "pytest", SERVER,
              _py_pytest("tests/test_hardening_2c_microvm.py"), 20),
        Suite("server-broker-tenant-state", "server tests/test_broker_tenant_state.py", "pytest",
              SERVER, _py_pytest("tests/test_broker_tenant_state.py"), 12),
        # main's site-demo lane shipped WITHOUT a gate entry, so it only ever ran
        # by hand — same gap this branch closed for its own suites.
        Suite("server-site", "server tests/test_site.py", "pytest", SERVER,
              _py_pytest("tests/test_site.py"), 12),
        Suite("server-string-panels-units", "server tests/test_string_panels_units.py", "pytest", SERVER,
              _py_pytest("tests/test_string_panels_units.py"), 57),
        # --- conversational agent spine (CONTRACT-ADDENDUM section 18) --- #
        # Separate suites for the same reason as the waves above: the gate/ledger
        # suites share on-disk approval + audit state and the router suites toggle
        # dispatch-secret env, so one pytest process cross-contaminates them.
        Suite("server-agent-policy", "server tests/test_agent_policy.py", "pytest", SERVER,
              _py_pytest("tests/test_agent_policy.py"), 33),
        Suite("server-agent-gate", "server tests/test_agent_gate.py", "pytest", SERVER,
              _py_pytest("tests/test_agent_gate.py"), 57),
        Suite("server-agent-gate-build-plan", "server tests/test_agent_gate_build_plan.py", "pytest", SERVER,
              _py_pytest("tests/test_agent_gate_build_plan.py"), 33),
        Suite("server-agent-gate-plan-off", "server tests/test_agent_gate_plan_off.py", "pytest", SERVER,
              _py_pytest("tests/test_agent_gate_plan_off.py"), 21),
        # TCM-04 cost transparency: tenant direct use and the aps:engine usage
        # observation. Hermetic (fixture rows, tmp_path marathon runs), exact count.
        Suite("server-cost-direct-use", "server tests/test_cost_direct_use.py", "pytest", SERVER,
              _py_pytest("tests/test_cost_direct_use.py"), 19),
        # SSD1 element 17, entity-scope containment: the turn's frozen binding
        # (17-A), its admission at the gate and /api/run (17-B1), and the backedge
        # identity rows whose fixtures 17-B1 extended. None of the three files was
        # registered before, so native CI never ran them. Floors are the counts
        # each file executes alone; nothing in them skips on a runner.
        Suite("server-entity-scope-binding", "server tests/test_entity_scope_binding.py",
              "pytest", SERVER, _py_pytest("tests/test_entity_scope_binding.py"), 75),
        Suite("server-entity-scope-admission", "server tests/test_entity_scope_admission.py",
              "pytest", SERVER, _py_pytest("tests/test_entity_scope_admission.py"), 53),
        # 17-C: a scoped write may change only its bound entity.
        Suite("server-entity-scope-containment", "server tests/test_entity_scope_containment.py",
              "pytest", SERVER, _py_pytest("tests/test_entity_scope_containment.py"), 104),
        Suite("server-backedge-author-identity", "server tests/test_backedge_author_identity.py",
              "pytest", SERVER, _py_pytest("tests/test_backedge_author_identity.py"), 44),
        # 17-B2: the admitted binding carried through the job, its durable
        # execution, both broker clients and the broker's request models.
        Suite("server-entity-scope-transport", "server tests/test_entity_scope_transport.py",
              "pytest", SERVER, _py_pytest("tests/test_entity_scope_transport.py"), 47),
        # Plan-first consent on the live gate path. Unregistered until now, so
        # it sat red on main for weeks after #1110 changed the action catalog.
        Suite("server-plan-first-gate", "server tests/test_plan_first_gate.py",
              "pytest", SERVER, _py_pytest("tests/test_plan_first_gate.py", "tests/test_plan_mode_turn_choice.py"), 5),
        # W14 admin self-edit lane (R7): branch-only platform-repo writes,
        # fundamental-path co-sign, landing handoff. Own process: it builds
        # real git repos and toggles the R7 rollout env.
        Suite("server-platform-customize", "server tests/test_platform_customize.py",
              "pytest", SERVER, _py_pytest("tests/test_platform_customize.py"), 95),
        Suite("server-platform-source-snapshot", "server tests/test_platform_source_snapshot.py",
              "pytest", SERVER, _py_pytest("tests/test_platform_source_snapshot.py"), 19),
        Suite("server-platform-source-ranges", "server commit-bound platform source ranges",
              "pytest", SERVER, _py_pytest("tests/test_platform_source_ranges.py"), 18),
        Suite("server-agent-router", "server tests/test_agent_router.py", "pytest", SERVER,
              # Four section-18 tests are intentionally parked because the
              # section-2.1 lane replaced that surface. Pin the complete reason
              # and require all 26 active tests, so any different or additional
              # skip fails the gate and this debt cannot grow silently.
              _py_pytest("tests/test_agent_router.py"), 26,
              allowed_skip_reasons=(_PARKED_AGENT_ROUTER_REASON,)),
        Suite("server-sessions-router", "server tests/test_sessions_router.py", "pytest", SERVER,
              _py_pytest("tests/test_sessions_router.py"), 46),
        Suite("server-context-packet", "server tests/test_context_packet.py", "pytest", SERVER,
              # 16 -> 17 on 2026-09-02: the packet's `checkout` now nulls an
              # ELAPSED lease, pinned in both states. Nothing here skips, so the
              # local count IS the CI count.
              _py_pytest("tests/test_context_packet.py"), 17),
        Suite("server-inline-authoring-context-packet", "server tests/test_context_packet_inline_authoring.py", "pytest", SERVER,
              _py_pytest("tests/test_context_packet_inline_authoring.py"), 8),
        Suite("server-contract-freeze", "server tests/test_contract_freeze.py", "pytest", SERVER,
              _py_pytest("tests/test_contract_freeze.py"), 14),
        Suite("server-lab-contract", "server tests/test_lab_contract.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_contract.py"), 117),
        Suite("server-lab-honesty", "server tests/test_lab_honesty.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_honesty.py"), 28),
        Suite("server-lab-placement", "server tests/test_lab_placement.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_placement.py"), 21),
        Suite("server-capture-lab-wave3", "server tests/test_capture_lab_wave3.py", "pytest", SERVER,
              _py_pytest("tests/test_capture_lab_wave3.py"), 76),
        Suite("server-lab-ops", "server tests/test_lab_ops_conformance.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_ops_conformance.py"), 188),
        Suite("server-lab-evaluate", "server tests/test_lab_evaluate.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_evaluate.py"), 119),
        # 64 collected: 36 execute without DATABASE_URL, 28 PostgreSQL twins skip.
        Suite("server-lab-worker", "server tests/test_lab_worker.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_worker.py"), 36, uses_database=True,
              database_skip_reasons=(r"platform DB unreachable: .+",)),
        Suite("server-lab-activation", "server tests/test_lab_activation.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_activation.py"), 49, uses_database=True,
              database_skip_reasons=(r"platform DB unreachable: .+",)),
        Suite("server-lab-surface", "server tests/test_lab_surface.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_surface.py") + ["tests/test_lab_corpus_recovery.py"], 36),
        Suite("server-estimator-handoff", "server tests/test_estimator_handoff.py", "pytest", SERVER,
              _py_pytest("tests/test_estimator_handoff.py"), 35),
        Suite("server-estimator-surface", "server tests/test_estimator_surface.py", "pytest", SERVER,
              _py_pytest("tests/test_estimator_surface.py"), 38),
        Suite("server-lab-artifacts", "server tests/test_lab_artifacts.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_artifacts.py"), 51, uses_database=True,
              database_skip_reasons=(r"platform DB unreachable: .+",)),
        Suite("server-lab-layouts", "server tests/test_lab_layouts.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_layouts.py"), 39),
        Suite("server-lab-widgets", "server tests/test_lab_widgets.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_widgets.py"), 47),
        # 24 collected: 12 SQLite cases and 12 PostgreSQL twins.
        Suite("server-lab-git-authority", "server tests/test_lab_git_authority.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_git_authority.py"), 12, uses_database=True,
              database_skip_reasons=(r"platform DB unreachable: .+",)),
        # 80 collected: 40 SQLite cases and 40 PostgreSQL twins.
        Suite("server-lab-git-cutover", "server tests/test_lab_git_cutover.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_git_cutover.py"), 40, uses_database=True,
              database_skip_reasons=(r"platform DB unreachable: .+",)),
        # 74 collected: 37 SQLite cases and 37 PostgreSQL twins.
        Suite("server-lab-git-write", "server tests/test_lab_git_write.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_git_write.py"), 37, uses_database=True,
              database_skip_reasons=(r"platform DB unreachable: .+",)),
        # 44 collected: 24 dependency-free cases and 20 PostgreSQL twins.
        Suite("server-lab-artifacts-git", "server Lab git mirror and stage policy", "pytest", SERVER,
              _py_pytest("tests/test_lab_artifacts_git.py") + ["tests/test_lab_stage_policy.py"], 24,
              uses_database=True, database_skip_reasons=(r"platform DB unreachable: .+",)),
        Suite("server-lab-run-store", "server tests/test_lab_run_store.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_run_store.py"), 27, uses_database=True,
              database_skip_reasons=(r"platform DB unreachable: .+",)),
        Suite("server-lab-corpus-export", "server tests/test_lab_corpus_export.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_corpus_export.py"), 6),
        # 48 collected: 24 SQLite cases and 24 PostgreSQL twins.
        Suite("server-lab-runs", "server tests/test_lab_runs.py", "pytest", SERVER,
              _unprivileged_pytest("tests/test_lab_runs.py"), 24, uses_database=True,
              database_skip_reasons=(r"platform DB unreachable: .+",)),
        Suite("server-lab-stream", "server tests/test_lab_stream.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_stream.py"), 30, uses_database=True,
              database_skip_reasons=(r"platform DB unreachable: .+",)),
        Suite("server-lab-tool-nodes", "server tests/test_lab_tool_nodes.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_tool_nodes.py"), 58),
        Suite("server-lab-tool-manifests", "server tests/test_lab_tool_manifests.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_tool_manifests.py"), 41),
        Suite("server-broker-lab-sandbox", "server tests/test_broker_lab_sandbox.py", "pytest", SERVER,
              _py_pytest("tests/test_broker_lab_sandbox.py"), 21),
        Suite("server-lab-diff", "server tests/test_lab_diff.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_diff.py"), 7),
        Suite("server-lab-registry", "server tests/test_lab_registry.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_registry.py"), 121),
        Suite("server-lab-validate", "server tests/test_lab_validate.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_validate.py"), 54),
        Suite("server-catalog-returns-schema", "server tests/test_catalog_returns_schema.py", "pytest", SERVER,
              _py_pytest("tests/test_catalog_returns_schema.py"), 3),
        Suite("server-lab-capability-coverage", "server tests/test_lab_capability_coverage.py", "pytest", SERVER,
              _py_pytest("tests/test_lab_capability_coverage.py"), 21),
        # AD4b: the Kit stream map is a superset of the harness stream events.
        Suite("server-kit-stream-superset", "server tests/test_kit_stream_superset.py", "pytest", SERVER,
              _py_pytest("tests/test_kit_stream_superset.py"), 6),
        Suite("server-auth-vocab-freeze", "server tests/test_auth_vocab_freeze.py", "pytest",
              SERVER, _py_pytest("tests/test_auth_vocab_freeze.py"), 18),
        Suite("server-billing-tiers", "server tests/test_billing_tiers.py", "pytest", SERVER,
              _py_pytest("tests/test_billing_tiers.py"), 30),
        Suite("server-broker-admission-reconciler", "server tests/test_broker_admission_reconciler.py", "pytest", SERVER,
              _py_pytest("tests/test_broker_admission_reconciler.py"), 64),
        # The per-tenant DAILY AUTHORING cap. Shipped without a gate entry, the
        # same gap the site-demo lane above had: only the WEB half of this
        # feature (web-author-quota-gate) was registered, so every server-side
        # test of the cap only ever ran by hand. The cap is a precondition for
        # stranger-facing authoring, so it does not get to be unenforced in CI.
        Suite("server-author-quota", "server tests/test_author_quota.py", "pytest", SERVER,
              _py_pytest("tests/test_author_quota.py"), 64),
        Suite("server-job-lanes", "server tests/test_job_lanes.py", "pytest", SERVER,
              _py_pytest("tests/test_job_lanes.py"), 12),
        # The T1 overlay lane's SERVER half. Only its platform/ half was
        # registered (platform-static picked up test_overlay_store_static.py);
        # these five files, 115 tests, ran nowhere in CI from the day the lane
        # shipped. That is how two live-only defects reached staging under a
        # green gate: the back-edge allowlist gap and the stdlib-platform
        # import shadow, both found by a real chat turn, neither by CI.
        # Floors are the executed counts measured on this tree 2026-08-04 with
        # no DATABASE_URL; every one of these files is dependency-free.
        # Live-APS catalog authority (2026-08-10): none of these four files was
        # registered, so the seam that gates real-USD APS routing (deps
        # provenance fold, router consumer, aps_live projection, generation
        # pins) ran nowhere in CI -- the same silent-gap failure mode the
        # comment above records. Floors are collected counts on this tree;
        # all four files are dependency-free (monkeypatch + tmp stores only).
        Suite("server-exact-write-pins", "server tests/test_exact_write_pins.py", "pytest",
              SERVER, _py_pytest("tests/test_exact_write_pins.py"), 13),
        Suite("server-catalog-read-fallback", "server tests/test_catalog_read_fallback.py",
              "pytest", SERVER, _py_pytest("tests/test_catalog_read_fallback.py"), 21),
        Suite("server-instant-catalog-metadata",
              "server tests/test_instant_catalog_metadata.py", "pytest", SERVER,
              _py_pytest("tests/test_instant_catalog_metadata.py"), 16),
        Suite("server-catalog-source-provenance",
              "server tests/test_catalog_tool_source_provenance.py", "pytest", SERVER,
              _py_pytest("tests/test_catalog_tool_source_provenance.py"), 24),
        Suite("server-overlay-propose", "server tests/test_overlay_propose.py", "pytest",
              SERVER, _py_pytest("tests/test_overlay_propose.py"), 13),
        Suite("server-overlay-decision", "server tests/test_overlay_decision.py", "pytest",
              SERVER, _py_pytest("tests/test_overlay_decision.py"), 21),
        Suite("server-overlay-routes-stream", "server tests/test_overlay_routes_stream.py",
              "pytest", SERVER, _py_pytest("tests/test_overlay_routes_stream.py"), 11),
        Suite("server-overlay-stream", "server tests/test_overlay_stream.py", "pytest",
              SERVER, _py_pytest("tests/test_overlay_stream.py"), 18),
        Suite("server-overlay-registry", "server tests/test_overlay_registry.py", "pytest",
              SERVER, _py_pytest("tests/test_overlay_registry.py"), 56),
        # One process per file (below) is exactly why the cross-file connection
        # leak this pins was invisible to CI: every file passed alone.
        Suite("server-jobs-connection-ownership",
              "server tests/test_jobs_connection_ownership.py", "pytest", SERVER,
              _py_pytest("tests/test_jobs_connection_ownership.py"), 12),
        Suite("server-agent-e2e", "server tests/test_agent_e2e.py", "pytest", SERVER,
              _py_pytest("tests/test_agent_e2e.py"), 4),
        # --- guest drawing uploads (CONTRACT-ADDENDUM section 19) --- #
        # One process per file, same isolation reasons as everything above:
        # these toggle LEAF_AUTH_LIVE / LEAF_GUEST_* env and share the guest
        # store + uploads staging dirs (isolated per-test via tmp_path).
        Suite("server-guest-uploads", "server tests/test_guest_uploads.py", "pytest", SERVER,
              _py_pytest("tests/test_guest_uploads.py"), 70),
        Suite("server-upload-extraction-concurrency", "server tests/test_x04_extraction_concurrency.py",
              "pytest", SERVER, _py_pytest("tests/test_x04_extraction_concurrency.py"), 7),
        # The APS-free DWG read lane (dwg2dxf -> dxf_intake) + engine toggle.
        # FIVE real-binary tests run wherever their tools are installed (the app
        # container ships them; see deploy/Dockerfile.app) and skip with these
        # exact allowlisted reasons everywhere else. The second reason covers the
        # two CAGE tests, which need util-linux's prlimit/setpriv as well as
        # dwg2dxf; the third covers the two seccomp-specific real tests, which
        # additionally need the compiled syscall-denylist file
        # deploy/Dockerfile.app bakes in — the cage and its seccomp filter are
        # what bound a memory-corruption exploit in the parser, so none of these
        # five may be allowed to skip for any OTHER reason.
        # Floor 25, not 22: 30 tests, of which exactly those 5 are host-gated, so
        # 25 is the count that must run EVERYWHERE. Raising it is what makes a
        # silently-lost cage or seccomp test a red gate rather than a smaller
        # green number.
        Suite("server-dwg-local-extract", "server tests/test_dwg_local_extract.py", "pytest",
              SERVER, _py_pytest("tests/test_dwg_local_extract.py"), 25,
              allowed_skip_reasons=(
                  r"dwg2dxf binary not installed on this host",
                  r"the real dwg2dxf plus util-linux prlimit/setpriv are not "
                  r"installed on this host",
                  r"needs the real app image: dwg2dxf, prlimit/setpriv, AND the "
                  r"compiled seccomp filter deploy/Dockerfile.app bakes in",
              )),
        # 37 total, 4 Linux cage cases, floor 33 on hosts without util-linux.
        Suite("server-dxf-extract-child", "server tests/test_dxf_extract_child.py", "pytest",
              SERVER, _py_pytest("tests/test_dxf_extract_child.py"), 33,
              allowed_skip_reasons=(
                  r"util-linux prlimit/setpriv are not available on this non-Linux host",
              )),
        # The cross-process fence probe uses POSIX fcntl and therefore skips on
        # Windows operator boxes. Linux CI executes it. Keep the Windows run
        # honest with the exact measured floor for every portable test and an
        # allowlist for only that named deployment-contract skip.
        # Floor 47, re-measured 2026-09-10 at origin/main 5bd6894f: Windows
        # executes 47 with that one skip, Linux CI (native build 41042fda)
        # executes 48. 47 is the minimum across both, so neither runner can red
        # on it; at 36, eleven portable tests could have vanished green. The skip
        # is a single unparametrized function, and the file's three `parametrize`
        # decorators are each over a literal list.
        Suite("server-guest-fail-closed", "server tests/test_guest_fail_closed.py", "pytest",
              SERVER, _py_pytest("tests/test_guest_fail_closed.py"), 47,
              allowed_skip_reasons=(r"fcntl is a Linux deployment contract",)),
        Suite("server-guest-purge", "server tests/test_guest_purge.py", "pytest", SERVER,
              _py_pytest("tests/test_guest_purge.py"), 14),
        Suite("server-guest-session-auth", "server tests/test_guest_session_auth.py", "pytest",
              SERVER, _py_pytest("tests/test_guest_session_auth.py"), 14),
        Suite("server-broker-upload-resolver", "server tests/test_broker_upload_resolver.py",
              "pytest", SERVER, _py_pytest("tests/test_broker_upload_resolver.py"), 22),
        # --- the golden-path composed e2e (this runner's sibling deliverable) --- #
        Suite("server-e2e-golden", "server tests/test_e2e_golden.py", "pytest", SERVER,
              _py_pytest("tests/test_e2e_golden.py"), 1),
        # --- registration sweep 2026-07-22 (census #17: suites shipped without --- #
        # --- gate entries; every count below measured one-process-per-file)   --- #
        Suite("server-catalog-version-pin", "server tests/test_catalog_and_version_pin.py",
              "pytest", SERVER, _py_pytest("tests/test_catalog_and_version_pin.py"), 23),
        Suite("server-rc-c02-unbound-read-idem", "server tests/test_unbound_read_idempotency.py",
              "pytest", SERVER, _py_pytest("tests/test_unbound_read_idempotency.py"), 7),
        Suite("server-live-lsp-resolution", "server tests/test_live_lsp_resolution.py",
              "pytest", SERVER, _py_pytest("tests/test_live_lsp_resolution.py"), 2),
        Suite("server-job-dwg-version", "server tests/test_job_dwg_version_persist.py",
              "pytest", SERVER, _py_pytest("tests/test_job_dwg_version_persist.py"), 6),
        # TCM-06 Cost Explorer import: hermetic (fake ce client, tmp_path output), exact count.
        Suite("server-cost-aws-import", "server tests/test_cost_aws_import.py",
              "pytest", SERVER, _py_pytest("tests/test_cost_aws_import.py"), 11),
        Suite("server-job-migration-concurrent", "server tests/test_job_migration_concurrent.py",
              "pytest", SERVER, _py_pytest("tests/test_job_migration_concurrent.py"), 1),
        Suite("server-job-migration-thread-race", "server tests/test_job_migration_thread_race.py",
              "pytest", SERVER, _py_pytest("tests/test_job_migration_thread_race.py"), 1),
        Suite("server-jobs-reaper-start-race", "server tests/test_jobs_reaper_start_race.py",
              "pytest", SERVER, _py_pytest("tests/test_jobs_reaper_start_race.py"), 2),
        Suite("server-project-proof-identity", "server PP-1 project proof identity", "pytest", SERVER,
              _py_pytest("tests/test_project_proof_identity.py"), 69,
              uses_database=True, database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",)),
        Suite("server-jobs-tenant-inflight-cap", "server tests/test_jobs_tenant_inflight_cap.py",
              "pytest", SERVER, _py_pytest("tests/test_jobs_tenant_inflight_cap.py"), 18,
              uses_database=True, database_skip_reasons=(
                  r"DATABASE_URL is required for PostgreSQL job tests",)),
        Suite("server-canonical-worker", "server tests/test_canonical_worker.py", "pytest",
              SERVER, _py_pytest("tests/test_canonical_worker.py") + ["tests/test_solar_graph_job_events.py", "tests/test_video_decode_worker.py"], 39),  # 2026-10-13: PP-3A1 measured +7, then +5 (posture and ready-after-cycle rows), then +2 (base abbreviations, owner generator).
        Suite("server-marathon-orchestration", "server tests/test_marathon_orchestration.py",
              "pytest", SERVER, _py_pytest("tests/test_marathon_orchestration.py"), 20),
        Suite("server-adapter-inverter", "server tests/test_inverter_placement_adapter.py",
              "pytest", SERVER, _py_pytest("tests/test_inverter_placement_adapter.py"), 1,
              allowed_skip_reasons=(
                  r"aws-inverter-placement source or its runtime deps \(numpy\) unavailable",
              )),
        Suite("server-adapter-combiner", "server tests/test_combiner_placement_adapter.py",
              "pytest", SERVER, _py_pytest("tests/test_combiner_placement_adapter.py"), 1,
              allowed_skip_reasons=(
                  r"aws-combiner-placement checkout is unavailable; adapter needs the real solver source",
              )),
        Suite("server-adapter-autofill", "server tests/test_autofill_adapter.py", "pytest",
              SERVER, _py_pytest("tests/test_autofill_adapter.py"), 13,
              allowed_skip_reasons=(
                  r"autofill-solver source absent, acknowledged via LEAF_AUTOFILL_SOLVER_ABSENT_OK=1",
              )),
        Suite("server-agent-approvals", "server tests/test_agent_approvals.py", "pytest",
              SERVER, _py_pytest("tests/test_agent_approvals.py"), 24),
        Suite("server-engine-changes", "server tests/test_engine_changes.py", "pytest",
              SERVER, _py_pytest("tests/test_engine_changes.py"), 23, db_gated=True),
        Suite("server-lab-mirror-ops", "server tests/test_lab_mirror_ops.py", "pytest",
              SERVER, _py_pytest("tests/test_lab_mirror_ops.py"), 23),
        Suite("server-approval-consume", "server tests/test_approval_consume.py", "pytest",
              SERVER, _py_pytest("tests/test_approval_consume.py"), 20),
        Suite("server-drawings-bootstrap", "server tests/test_drawings_bootstrap.py", "pytest",
              SERVER, _py_pytest("tests/test_drawings_bootstrap.py"), 23),
        Suite("server-drawings-bootstrap-scope-callers", "server tests/test_drawings_bootstrap_scope_callers.py", "pytest",
              SERVER, _py_pytest("tests/test_drawings_bootstrap_scope_callers.py"), 33),
        # NOT db_gated on purpose: this file's authority-selector and legacy-contract
        # tests need no database, and its DB-only tests skip themselves via
        # @requires_database. Gating the whole suite would hide the un-gated half on
        # a clean checkout. Four structural tests execute without a database; the
        # race tests run against the gate's DSN (uses_database). Their DATABASE_URL
        # skip is tolerated only on a DB-less host: native CI starts its own
        # PostgreSQL, so a race test that skips there is a FAIL, never a quiet green.
        Suite("server-drawing-authority-postgres",
              "server tests/test_drawing_upload_authority_postgres.py", "pytest",
              SERVER, _py_pytest("tests/test_drawing_upload_authority_postgres.py"), 4,
              uses_database=True, database_skip_reasons=(
                  r"PostgreSQL race test requires explicit DATABASE_URL",)),
        Suite("server-entitlements", "server tests/test_entitlements.py", "pytest", SERVER,
              _py_pytest("tests/test_entitlements.py"), 26),
        Suite("server-policy-unavailable-paths", "server tests/test_policy_unavailable_paths.py",
              "pytest", SERVER, _py_pytest("tests/test_policy_unavailable_paths.py"), 2),
        Suite("server-entitlements-converse", "server tests/test_entitlements_converse.py",
              "pytest", SERVER, _py_pytest("tests/test_entitlements_converse.py"), 6),
        Suite("server-surface-entitlements", "server tests/test_surface_entitlements.py", "pytest", SERVER,
              _py_pytest("tests/test_surface_entitlements.py"), 9),
        Suite("server-hardening-1c", "server tests/test_hardening_1c.py", "pytest", SERVER,
              _py_pytest("tests/test_hardening_1c.py"), 59),
        Suite("server-hardening-1f", "server test_hardening_1f.py", "pytest", SERVER,
              _py_pytest("test_hardening_1f.py"), 8),
        Suite("server-hardening-2b", "server tests/test_hardening_2b.py", "pytest", SERVER,
              # 17 -> 19 on 2026-08-17: the sandbox child's loader path is now
              # DERIVED from this interpreter (it died rc=127 in ld.so on the
              # CodeBuild image), so an inherited LD_LIBRARY_PATH being scrubbed
              # AND the child still booting are each their own named test.
              _py_pytest("tests/test_hardening_2b.py"), 19),
        # (test_hardening_2c_microvm.py is registered above as "server-microvm";
        # it was listed twice, running the same 14 tests for no added coverage.)
        Suite("server-hardening-3b", "server tests/test_hardening_3b.py", "pytest", SERVER,
              # 14 -> 15 on 2026-09-02: matrix item 7 gained its read-side twin
              # (GET /versions withholds an elapsed lease). Nothing in this suite
              # skips, so the local count IS the CI count.
              _py_pytest("tests/test_hardening_3b.py"), 15),
        # The opaque checkout capability's own unit acceptance. Separate from the
        # HTTP suites because the SUBJECT binding only exists with auth live, and
        # those suites run against the LEAF_AUTH_LIVE=0 header stub.
        Suite("server-checkout-capability", "server tests/test_checkout_capability.py",
              "pytest", SERVER, _py_pytest("tests/test_checkout_capability.py"), 29),
        Suite("server-assistant-drawing-write-run", "server tests/test_assistant_drawing_write_run.py",
              "pytest", SERVER, _py_pytest("tests/test_assistant_drawing_write_run.py"), 8),
        # The legacy checkout's CROSS-PROCESS acceptance. Spawns real OS
        # processes, so it is the only suite that can catch the ownership bypass
        # a per-process threading lock cannot see. No skipif: `fcntl` is the
        # Linux path and `msvcrt` the Windows one, and both must execute.
        Suite("server-checkout-crossproc", "server tests/test_checkout_crossproc.py",
              "pytest", SERVER, _py_pytest("tests/test_checkout_crossproc.py"), 41),
        Suite("server-hardening-quota", "server tests/test_hardening_quota.py", "pytest",
              SERVER, _py_pytest("tests/test_hardening_quota.py"), 11),
        Suite("server-quota-shape", "server tests/test_quota_shape.py", "pytest", SERVER,
              _py_pytest("tests/test_quota_shape.py"), 12),
        Suite("server-session-event-cas", "server conditional session event append", "pytest", SERVER,
              _py_pytest("tests/test_session_event_cas.py"), 60),
        Suite("server-session-store", "server tests/test_session_store.py", "pytest", SERVER,
              _py_pytest("tests/test_session_store.py"), 24),
        Suite("server-sessions-routes", "server tests/test_sessions_routes.py", "pytest",
              SERVER, _py_pytest("tests/test_sessions_routes.py"), 43),
        Suite("server-turn-runner", "server tests/test_turn_runner.py", "pytest", SERVER,
              _py_pytest("tests/test_turn_runner.py"), 62),
        # g1a canonical e2e self-skips without a reachable Postgres; gate it the
        # same way as the platform suite so the skip is visible, not silent.
        Suite("server-g1a-canonical-e2e", "server tests/test_g1a_canonical_e2e.py", "pytest",
              SERVER, _py_pytest("tests/test_g1a_canonical_e2e.py"), 1, db_gated=True),
        Suite("server-engine-registry-scripts", "server tests/test_engine_registry_scripts.py",
              "pytest", SERVER, _py_pytest("tests/test_engine_registry_scripts.py"), 7),
        Suite("server-cost-internal", "server tests/test_cost_internal.py",
              "pytest", SERVER, _py_pytest("tests/test_cost_internal.py"), 34),
        # kind:appbundle activity spec + LINE/TEXT intake (2026-09-01): generic platform
        # capabilities, dependency-free.
        Suite("server-appbundle-activity-spec", "server tests/test_appbundle_activity_spec.py",
              "pytest", SERVER, _py_pytest("tests/test_appbundle_activity_spec.py"), 7),
        # X04 generic module counting and dependency replay, synthetic and offline
        # (242 files, 407.6s single-threaded -> 4 interleaved slices ~102s each).
        *(_x04_intake_selection_suites((
            "tests/test_count_modules.py",
            "tests/test_drawing_dependency_report.py",
                  "tests/test_x04_candidate_metadata_types.py",
                  "tests/test_x04_count_differential.py",
                  "tests/test_x04_count_json_roundtrip.py",
                  "tests/test_x04_count_precision_boundary.py",
                  "tests/test_x04_cross_kind_handle_conflicts.py",
                  "tests/test_x04_dependency_control_characters.py",
                  "tests/test_x04_dependency_flag_contract.py",
                  "tests/test_x04_dependency_network_isolation.py",
                  "tests/test_x04_dependency_record_boundaries.py",
                  "tests/test_x04_dependency_replay_schema.py",
                  "tests/test_x04_dependency_section_boundaries.py",
                  "tests/test_x04_dependency_unicode_identity.py",
                  "tests/test_x04_empty_drawing_replay.py",
                  "tests/test_x04_handle_hex_identity.py",
                  "tests/test_x04_handleless_identity.py",
                  "tests/test_x04_hashseed_determinism.py",
                  "tests/test_x04_intake_selection_e2e.py",
                  "tests/test_x04_irrelevant_record_invariance.py",
                  "tests/test_x04_minsert_arrays.py",
                  "tests/test_x04_module_selection_failures.py",
                  "tests/test_x04_optimized_validation.py",
                  "tests/test_x04_original_byte_encodings.py",
                  "tests/test_x04_original_bytes_replay.py",
                  "tests/test_x04_parallel_replay.py",
                  "tests/test_x04_polygon_numeric_limits.py",
                  "tests/test_x04_polygon_planarity.py",
                  "tests/test_x04_polygon_topology.py",
                  "tests/test_x04_polygon_vertex_cycles.py",
                  "tests/test_x04_polyline_curve_fields.py",
                  "tests/test_x04_replay_extension_fields.py",
                  "tests/test_x04_replay_schema_failures.py",
                  "tests/test_x04_saved_byte_integrity.py",
                  "tests/test_x04_saved_intake_replay.py",
                  "tests/test_x04_selection_argument_contract.py",
                  "tests/test_x04_selection_drawing_isolation.py",
                  "tests/test_x04_selection_envelope_consistency.py",
                  "tests/test_x04_selection_failure_recovery.py",
                  "tests/test_x04_selector_type_failures.py",
                  "tests/test_x04_set_identity_collisions.py",
                  "tests/test_x04_space_layout_types.py",
                  "tests/test_x04_polyline_closed_flags.py",
                  "tests/test_x04_polygon_affine_invariance.py",
                  "tests/test_x04_dependency_duplicate_conflicts.py",
                  "tests/test_x04_untrusted_derived_counts.py",
                  "tests/test_x04_bigfont_dependencies.py",
                  "tests/test_x04_overlay_replay_consistency.py",
                  "tests/test_x04_intake_truncation_recovery.py",
                  "tests/test_x04_export_atomic_failures.py",
                  "tests/test_x04_evidence_cli_json_boundaries.py",
                  "tests/test_x04_evidence_claim_tampering.py",
                  "tests/test_x04_evidence_cli_streams.py",
                  "tests/test_x04_evidence_path_aliases.py",
                  "tests/test_x04_evidence_concurrent_writers.py",
                  "tests/test_x04_evidence_extension_policy.py",
                  "tests/test_x04_evidence_broken_pipe.py",
                  "tests/test_x04_evidence_nesting_limits.py",
                  "tests/test_x04_evidence_scalar_type_confusion.py",
                  "tests/test_x04_evidence_encoding_boundaries.py",
                  "tests/test_x04_evidence_destination_types.py",
                  "tests/test_x04_evidence_stdin_pipeline.py",
                  "tests/test_x04_evidence_integer_token_limits.py",
                  "tests/test_x04_evidence_input_budget.py",
                  "tests/test_x04_evidence_cli_argument_contract.py",
                  "tests/test_x04_evidence_short_reads.py",
                  "tests/test_x04_evidence_stdout_flush.py",
                  "tests/test_x04_evidence_diagnostic_injection.py",
                  "tests/test_x04_evidence_export_fixed_point.py",
                  "tests/test_x04_evidence_output_budget.py",
                  "tests/test_x04_evidence_short_writes.py",
                  "tests/test_x04_evidence_input_size_races.py",
                  "tests/test_x04_evidence_seeded_mutations.py",
                  "tests/test_x04_evidence_registry_failures.py",
                  "tests/test_x04_evidence_file_finalization.py",
                  "tests/test_x04_evidence_cancel_cleanup.py",
                  "tests/test_x04_evidence_early_output_refusal.py",
                  "tests/test_x04_evidence_temp_short_writes.py",
                  "tests/test_x04_evidence_cleanup_failures.py",
                  "tests/test_x04_evidence_absent_stdin.py",
                  "tests/test_x04_evidence_ascii_locale.py",
                  "tests/test_x04_evidence_compare.py",
                  "tests/test_x04_evidence_batch.py",
                  "tests/test_x04_evidence_equivalent_json_spellings.py",
                  "tests/test_x04_comparison_delta_algebra.py",
                  "tests/test_x04_review_path_aliases.py",
                  "tests/test_x04_batch_occurrence_order.py",
                  "tests/test_x04_comparison_stdin_budgets.py",
                  "tests/test_x04_comparison_forged_sides.py",
                  "tests/test_x04_batch_input_budget_isolation.py",
                  "tests/test_x04_review_publication_failures.py",
                  "tests/test_x04_comparison_dependency_row_deltas.py",
                  "tests/test_x04_review_argument_contract.py",
                  "tests/test_x04_batch_cancellation.py",
                  "tests/test_x04_comparison_semantic_scope.py",
                  "tests/test_x04_batch_terminal_boundaries.py",
                  "tests/test_x04_batch_repeated_path_changes.py",
                  "tests/test_x04_comparison_cancellation.py",
                  "tests/test_x04_review_strict_json.py",
                  "tests/test_x04_review_concurrent_budgets.py",
                  "tests/test_x04_review_subprocess_chain.py",
                  "tests/test_x04_review_hashseed_determinism.py",
                  "tests/test_x04_batch_read_fault_isolation.py",
                  "tests/test_x04_comparison_three_way_laws.py",
                  "tests/test_x04_review_concurrent_writers.py",
                  "tests/test_x04_review_optimized_python.py",
                  "tests/test_x04_cross_tool_schema_confusion.py",
                  "tests/test_x04_batch_permutation_law.py",
                  "tests/test_x04_comparison_selection_only_deltas.py",
                  "tests/test_x04_review_encoding_boundaries.py",
                  "tests/test_x04_review_literal_operands.py",
                  "tests/test_x04_review_destination_types.py",
                  "tests/test_x04_comparison_report_contract.py",
                  "tests/test_x04_batch_report_contract.py",
                  "tests/test_x04_review_report_cli_boundaries.py",
                  "tests/test_x04_report_validator_subprocess_chain.py",
                  "tests/test_x04_report_validator_extension_scope.py",
                  "tests/test_x04_report_validator_publication_interrupts.py",
                  "tests/test_x04_report_validator_metamorphic.py",
                  "tests/test_x04_report_validator_runtime_modes.py",
                  "tests/test_x04_report_validator_alias_matrix.py",
                  "tests/test_x04_report_validator_concurrent_limits.py",
                  "tests/test_x04_report_validator_stream_faults.py",
                  "tests/test_x04_report_validator_arguments.py",
                  "tests/test_x04_report_validator_writer_races.py",
                  "tests/test_x04_report_validator_missing_stdin.py",
                  "tests/test_x04_report_validator_diagnostic_controls.py",
                  "tests/test_x04_packet_cross_binding.py",
                  "tests/test_x04_packet_reference_failures.py",
                  "tests/test_x04_packet_replay_chain.py",
                  "tests/test_x04_packet_json_limits.py",
                  "tests/test_x04_packet_publication_faults.py",
                  "tests/test_x04_packet_reference_metamorphic.py",
                  "tests/test_x04_packet_runtime_modes.py",
                  "tests/test_x04_packet_argument_aliases.py",
                  "tests/test_x04_packet_schema_type_matrix.py",
                  "tests/test_x04_packet_parallel_isolation.py",
                  "tests/test_x04_packet_stream_recovery.py",
                  "tests/test_x04_packet_validated_cache.py",
                  "tests/test_x04_packet_selection_only_binding.py",
                  "tests/test_x04_packet_dependency_only_binding.py",
                  "tests/test_x04_packet_failed_batch_binding.py",
                  "tests/test_x04_packet_output_independence.py",
                  "tests/test_x04_packet_assembly.py",
                  "tests/test_x04_packet_multiple_drawings.py",
                  "tests/test_x04_packet_comparison_chain.py",
                  "tests/test_x04_packet_equal_payload_ids.py",
                  "tests/test_x04_assembly_manifest_types.py",
                  "tests/test_x04_assembly_byte_boundaries.py",
                  "tests/test_x04_assembly_read_faults.py",
                  "tests/test_x04_assembly_relocation.py",
                  "tests/test_x04_assembly_total_budget.py",
                  "tests/test_x04_assembly_concurrent_writers.py",
                  "tests/test_x04_assembly_source_churn.py",
                  "tests/test_x04_assembly_encoding_boundaries.py",
                  "tests/test_x04_assembly_path_contract.py",
                  "tests/test_x04_assembly_arguments.py",
                  "tests/test_x04_assembly_nesting_limits.py",
                  "tests/test_x04_assembly_destination_types.py",
                  "tests/test_x04_assembly_runtime_modes.py",
                  "tests/test_x04_assembly_concurrent_budgets.py",
                  "tests/test_x04_assembly_diagnostic_controls.py",
                  "tests/test_x04_assembly_manifest_metamorphic.py",
                  "tests/test_x04_assembly_source_role_confusion.py",
                  "tests/test_x04_assembly_source_pins.py",
                  "tests/test_x04_assembly_publication_faults.py",
                  "tests/test_x04_assembly_output_budget.py",
                  "tests/test_x04_assembly_alias_matrix.py",
                  "tests/test_x04_assembly_repeated_path_pins.py",
                  "tests/test_x04_assembly_pin_call_isolation.py",
                  "tests/test_x04_assembly_pinned_forgery.py",
                  "tests/test_x04_assembly_pin_failure_precedence.py",
                  "tests/test_x04_assembly_manifest_pin.py",
                  "tests/test_x04_assembly_hash_cancellation.py",
                  "tests/test_x04_assembly_misplaced_pins.py",
                  "tests/test_x04_pinned_assembly_portability.py",
                  "tests/test_x04_assembly_required_pins.py",
                  "tests/test_x04_assembly_manifest_pin_isolation.py",
                  "tests/test_x04_assembly_manifest_redirect_pins.py",
                  "tests/test_x04_manifest_pin_runtime_matrix.py",
                  "tests/test_x04_packet_pin.py",
                  "tests/test_x04_packet_pin_read_races.py",
                  "tests/test_x04_packet_pin_semantic_refusal.py",
                  "tests/test_x04_packet_pin_call_isolation.py",
                  "tests/test_x04_packet_hash_cancellation.py",
                  "tests/test_x04_packet_pin_failure_precedence.py",
                  "tests/test_x04_full_pin_chain_replay.py",
                  "tests/test_x04_packet_pin_serialization_matrix.py",
                  "tests/test_x04_report_pin.py",
                  "tests/test_x04_report_pin_semantic_refusal.py",
                  "tests/test_x04_report_pin_read_races.py",
                  "tests/test_x04_report_pin_isolation.py",
                  "tests/test_x04_report_pin_hash_cancellation.py",
                  "tests/test_x04_report_pin_failure_precedence.py",
                  "tests/test_x04_report_pin_serialization_matrix.py",
                  "tests/test_x04_report_pin_packet_handoff.py",
                  "tests/test_x04_report_schema_guard_boundaries.py",
                  "tests/test_x04_report_schema_guard_pin_order.py",
                  "tests/test_x04_report_schema_guard_isolation.py",
                  "tests/test_x04_schema_guard_serializations.py",
                  "tests/test_x04_schema_guard_runtime_matrix.py",
                  "tests/test_x04_schema_guard_read_races.py",
                  "tests/test_x04_schema_guard_packet_handoff.py",
                  "tests/test_x04_expected_drawing_boundaries.py",
                  "tests/test_x04_expected_drawing_literal_identity.py",
                  "tests/test_x04_expected_drawing_failure_order.py",
                  "tests/test_x04_expected_drawing_serializations.py",
                  "tests/test_x04_expected_drawing_runtime_matrix.py",
                  "tests/test_x04_expected_drawing_read_races.py",
                  "tests/test_x04_expected_drawing_call_isolation.py",
                  "tests/test_x04_artifact_pin_boundaries.py",
                  "tests/test_x04_artifact_pin_failure_order.py",
                  "tests/test_x04_artifact_pin_buffer_binding.py",
                  "tests/test_x04_artifact_pin_cancellation.py",
                  "tests/test_x04_artifact_pin_serializations.py",
                  "tests/test_x04_artifact_pin_runtime_matrix.py",
                  "tests/test_x04_artifact_pin_call_isolation.py",
                  "tests/test_x04_packet_inventory_arguments.py",
                  "tests/test_x04_packet_inventory_substitution.py",
                  "tests/test_x04_packet_inventory_precedence.py",
                  "tests/test_x04_packet_inventory_serializations.py",
                  "tests/test_x04_packet_inventory_runtime_matrix.py",
                  "tests/test_x04_packet_inventory_read_races.py",
                  "tests/test_x04_packet_inventory_call_isolation.py",
                  "tests/test_x04_report_inventory.py",
                  "tests/test_x04_report_inventory_arguments.py",
                  "tests/test_x04_report_inventory_substitution.py",
                  "tests/test_x04_report_inventory_precedence.py",
                  "tests/test_x04_report_inventory_serializations.py",
                  "tests/test_x04_report_inventory_runtime_matrix.py",
                  "tests/test_x04_report_inventory_read_races.py",
                  "tests/test_x04_report_inventory_call_isolation.py",
                  "tests/test_x04_packet_drawing_arguments.py",
                  "tests/test_x04_packet_drawing_substitution.py",
                  "tests/test_x04_packet_drawing_precedence.py",
                  "tests/test_x04_packet_drawing_serializations.py",
                  "tests/test_x04_packet_drawing_runtime_matrix.py",
                  "tests/test_x04_packet_drawing_read_races.py",
                  "tests/test_x04_packet_drawing_call_isolation.py",
                  "tests/test_x04_operand_binding_arguments.py",
                  "tests/test_x04_operand_binding_substitution.py",
                  "tests/test_x04_operand_binding_precedence.py",
        ))),
        Suite("server-dxf-intake-leaf-records", "server DXF intake of Branch LEAF records",
              "pytest", SERVER, _py_pytest("tests/test_dxf_intake_leaf_records.py"), 8),
        Suite("server-dxf-intake-lines-text", "server DXF intake and offline drawing authoring",
              "pytest", SERVER, _py_pytest("tests/test_dxf_intake_lines_text.py") + [
                  "tests/test_x03_offline_drawing_author.py", "tests/test_x03_beam_author_product.py", "tests/test_x06_layer_subtotals.py",
                  "tests/test_x03_route_author_product.py", "tests/test_x03_nested_layer_author.py",
                  "tests/test_x03_nested_beam_author.py", "tests/test_x03_spline_beam_author.py",
                  "tests/test_x03_joined_spline_author.py",
                  "tests/test_x03_oblique_spline_author.py",
                  "tests/test_x03_periodic_spline_author.py", "tests/test_x03_clip_holes_author.py",
                  "tests/test_x03_clip_components_author.py", "tests/test_x03_clip_empty_author.py", "tests/test_x03_clip_cache_author.py", "tests/test_x03_clip_collinear_author.py", "tests/test_x03_clip_origin_author.py", "tests/test_x03_oblique_clip_author.py", "tests/test_x03_clip_exclusion_union_author.py", "tests/test_x03_clip_regroup_author.py", "tests/test_x03_viewport_panel_author.py", "tests/test_x03_reflected_clip_author.py", "tests/test_x03_clip_contact_author.py", "tests/test_x03_spline_poles_author.py", "tests/test_x03_spline_cusp_author.py", "tests/test_x03_spline_fit_only_author.py", "tests/test_x03_spline_degree_author.py", "tests/test_x03_spline_weight_scale_author.py", "tests/test_x03_spline_shear_author.py", "tests/test_x03_spline_units_author.py", "tests/test_x03_spline_subdivision_author.py", "tests/test_x03_spline_budget_author.py", "tests/test_x03_reversed_spline_author.py", "tests/test_x03_spline_refinement_author.py", "tests/test_x03_spline_parameter_author.py", "tests/test_x03_coincident_beam_author.py", "tests/test_x03_large_coordinate_author.py", "tests/test_x03_discontinuous_spline_author.py", "tests/test_x03_clip_budget_author.py", "tests/test_x03_clipped_area_author.py", "tests/test_x03_state_clip_author.py", "tests/test_x03_clipped_block_author.py", "tests/test_x03_dynamic_visibility_author.py", "tests/test_x03_aisle_detour_author.py",
                  "tests/test_x03_beam_openings_author.py", "tests/test_x03_revision_panel_moves.py",
                  "tests/test_x03_spatial_route_clearance.py", "tests/test_x03_scaled_curve_author.py", "tests/test_x03_ocs_arc_author.py", "tests/test_x03_block_basepoint_author.py", "tests/test_x03_polyline3d_author.py", "tests/test_x03_minsert_beam_author.py", "tests/test_x03_oblique_ellipse_author.py", "tests/test_x03_bulge_beam_author.py",
                  "tests/test_x03_multibundle_author.py", "tests/test_x03_instance_openings_author.py",
                  "tests/test_x03_stepped_clearance_author.py",
              ], 91),
        # W4g engine reach (2026-09-04): the intake -> DXF synthesizer (the
        # pinned inverse of dxf_intake), the drawing DXF route with its three
        # fail-closed legs, and the browser-edited version write-back (card
        # F-3, which had no row until this slice). Dependency-free, no skips.
        Suite("server-intake-dxf", "server tests/test_intake_dxf.py", "pytest", SERVER,
              _py_pytest("tests/test_intake_dxf.py"), 19),
        # DXF1b: R2000 envelope; five cases execute without optional ezdxf.
        Suite("server-intake-dxf-envelope", "server tests/test_intake_dxf_envelope.py", "pytest", SERVER,
              _py_pytest("tests/test_intake_dxf_envelope.py"), 5,
              allowed_skip_reasons=(r"could not import 'ezdxf': .*",)),
        Suite("server-drawing-dxf-route", "server tests/test_drawing_dxf_route.py", "pytest", SERVER,
              _py_pytest("tests/test_drawing_dxf_route.py"), 10),
        Suite("server-drawing-plan-grammar", "server tests/test_drawing_plan_grammar.py", "pytest", SERVER,
              _py_pytest("tests/test_drawing_plan_grammar.py"), 12),
        Suite("server-save-edited-version", "server tests/test_save_edited_version.py", "pytest", SERVER,
              _py_pytest("tests/test_save_edited_version.py"), 9),
        # issue #29 red-suite registry (https://github.com/Evan-Haug/leaf-web-demo/issues/29):
        # all six now fixed-then-registered. test_sessions_e2e's measured "7 errors"
        # were purely its module `harness` fixture failing `npm run build` in a
        # worktree with no harness node_modules — NOT a code defect; it passes 9/9
        # once the harness is installed (the same harness the harness-vitest/tsc
        # suites require). It self-builds the harness on setup (~14s).
        Suite("server-sessions-e2e", "server tests/test_sessions_e2e.py", "pytest", SERVER,
              _py_pytest("tests/test_sessions_e2e.py"), 9),
        Suite("server-capabilities-promotion", "server tests/test_capabilities_promotion.py",
              "pytest", SERVER, _py_pytest("tests/test_capabilities_promotion.py") +
              ["tests/test_capabilities_project_runs_post.py"], 11),
        # Like test_capabilities_project_runs_post.py, uses the test_sip_r5_routes lane fixture with plain server pytest and no database flags.
        Suite("server-capabilities-project-read", "server tests/test_capabilities_project_read.py",
              "pytest", SERVER, _py_pytest("tests/test_capabilities_project_read.py"), 8),
        # The two cross-repo contract checks read the website validator out of a
        # SIBLING checkout that this deliberately hermetic workflow does not have,
        # so they skip on CI and execute only on an operator box that has both
        # repos. The suite's own helper documents that posture: the skip is
        # opt-out, and LEAF_CONTRACT_STRICT=1 turns it into a hard failure in a
        # job that HAS both checkouts.
        # KNOWN GAP, named rather than hidden: while this reason is allowlisted,
        # cross-repo drift between leaf-web-demo and leaf_website is NOT verified
        # by this gate. Closing it needs a job with both repos checked out and
        # LEAF_CONTRACT_STRICT=1, which is a credentials change beyond this suite.
        Suite("server-product-capability-catalog",
              "server tests/test_product_capability_availability.py",
              # Floor is 54, the count that executes WITHOUT the sibling repo. The
              # old 56 was measured on an operator box that has it, so CI executed
              # 54 and failed the floor even once the skip itself was allowlisted.
              # An operator box still runs 56 and reports upward drift, not a pass.
              "pytest", SERVER, _py_pytest("tests/test_product_capability_availability.py"), 54,
              allowed_skip_reasons=(
                  r"cannot read the website validator from origin/main: [\s\S]*"
                  r"Cross-repo contract drift is UNVERIFIED in this run\.",)),
        Suite("server-capabilities-cold-import", "server tests/test_capabilities_cold_import.py", "pytest",
              SERVER, _py_pytest("tests/test_capabilities_cold_import.py"), 1),
        # --- broker keystone (census #4, 2026-07-22): test_broker_boundary's --- #
        # one red was a stale pre-§19 assertion (offline `dwg` no longer
        # ignored) — fixed and registered per the #29 fix-then-register rule.
        # The no-da-imports static invariant + §8 ledger-line schema freeze
        # gates ride the same lane.
        # Floor 86, re-measured 2026-09-10 at origin/main 5bd6894f. It sat at 59
        # while the suite executed 86 on BOTH a Windows host and Linux CI (native
        # leaf-ci-leaf-web-demo build 41042fda), so 27 could have vanished behind
        # an "(executed-count drift: ...)" note and still reported green. 86 is
        # safe on every runner: 48 test functions plus seven `parametrize`
        # decorators, each over a literal list, and no skipif, pytest.skip,
        # importorskip, xfail, or platform branching anywhere in the file. The
        # one host-sensitive test, the live-dwg symlink guard, falls back to
        # patching `Path.is_symlink` when the host refuses to create a link, so
        # it EXECUTES there rather than skipping.
        Suite("server-broker-boundary", "server tests/test_broker_boundary.py", "pytest",
              SERVER, _py_pytest("tests/test_broker_boundary.py") + ["tests/test_broker_egress_harness.py"], 86),
        Suite("server-tool-loader-starter-fallback", "server tests/test_tool_loader_starter_fallback.py", "pytest",
              SERVER, _py_pytest("tests/test_tool_loader_starter_fallback.py"), 20),
        # The /broker/run-plan route, boundary's companion: it owns the live-write
        # entry point's schema, identity, fail-closed and readiness-cache contracts.
        # Registered per the #29 fix-then-register rule after it sat UNREGISTERED
        # and drifted red on main (8 of 18 failing, unseen by CI, 2026-09-10): the
        # stale bodies predated `_execute_plan` loading the APS client BEFORE the
        # Activity read, and `readiness()` growing a `contract` kwarg.
        # Floor 22, measured 2026-09-10 and safe on every runner: 10 test
        # functions, five carrying a `parametrize` over a literal list (7+2+4+2+2),
        # so 5 + 17 = 22, with no skipif, pytest.skip, importorskip, xfail, or
        # platform/env branching anywhere in the file to collect or execute fewer.
        Suite("server-broker-run-plan", "server tests/test_broker_run_plan.py", "pytest",
              SERVER, _py_pytest("tests/test_broker_run_plan.py"), 22),
        Suite("server-live-mutation-plan",
              "server tests/test_live_mutation_plan.py", "pytest", SERVER,
              _py_pytest("tests/test_live_mutation_plan.py"), 34),
        # W4g-7b: non-associative dimensions through contract v3, server side.
        # One process per file, same isolation convention as the waves above.
        # test_w4g7b_02s/03s/04s each carry one accoreconsole canary
        # (`@pytest.mark.skipif(not ACCORECONSOLE.exists(), ...)`), a visible
        # skip when no console is found; the resolver picks the newest installed
        # year. Floors are the counts that execute WITHOUT it.
        Suite("server-w4g7b-00s", "server tests/test_w4g7b_00s.py", "pytest", SERVER,
              _py_pytest("tests/test_w4g7b_00s.py"), 32),
        Suite("server-w4g7c-01s", "server tests/test_w4g7c_01s.py", "pytest", SERVER,
              _py_pytest("tests/test_w4g7c_01s.py"), 19),
        Suite("server-w4g7c-02s", "server tests/test_w4g7c_02s.py", "pytest", SERVER,
              _py_pytest("tests/test_w4g7c_02s.py"), 25),
        Suite("server-w4g7c-03s", "server tests/test_w4g7c_03s.py", "pytest", SERVER,
              _py_pytest("tests/test_w4g7c_03s.py"), 37),
        Suite("server-w4g7b-01s", "server tests/test_w4g7b_01s.py", "pytest", SERVER,
              [*_py_pytest("tests/test_w4g7b_01s.py"), "tests/test_x04_anonymous_block_intake.py"], 58),
        Suite("server-w4g7b-02s", "server tests/test_w4g7b_02s.py", "pytest", SERVER,
              _py_pytest("tests/test_w4g7b_02s.py"), 64,
              allowed_skip_reasons=(r"no AutoCAD console found; .+",)),
        Suite("server-w4g7b-03s", "server tests/test_w4g7b_03s.py", "pytest", SERVER,
              _py_pytest("tests/test_w4g7b_03s.py"), 40,
              allowed_skip_reasons=(r"no AutoCAD console found; .+",)),
        Suite("server-w4g7b-04s", "server tests/test_w4g7b_04s.py", "pytest", SERVER,
              _py_pytest("tests/test_w4g7b_04s.py"), 57,
              allowed_skip_reasons=(r"no AutoCAD console found; .+",)),
        # W4g-7b-06i: the fixed-engine canary over the whole enabled v3 case
        # set (INSERT, styled LINE, both dimension types, a property setter
        # riding a created entity's A: ordinal). Floor 2 is the count WITHOUT
        # the canary (the mock round trip and the skip-visibility row); the
        # canary's skip reason names the console search it performed, using
        # the same resolver reason as the siblings above.
        Suite("server-w4g7b-06i", "server tests/test_w4g7b_06i.py", "pytest", SERVER,
              _py_pytest("tests/test_w4g7b_06i.py"), 2,
              allowed_skip_reasons=(r"no AutoCAD console found; .+",)),
        # W4g-3a: the contract v2 (the browser engine's saves through the same
        # closed plan), 42 rows over literal parametrize lists, no skip gates.
        Suite("server-mutation-contract-v2",
              "server tests/test_mutation_contract_v2.py", "pytest", SERVER,
              _py_pytest("tests/test_mutation_contract_v2.py"), 42),
        Suite("server-plan-conformance-corpus",
              "server tests/test_plan_conformance_corpus.py", "pytest", SERVER,
              _py_pytest("tests/test_plan_conformance_corpus.py"), 52),
        Suite("server-panel-transforms",
              "server tests/test_panel_transforms.py", "pytest", SERVER,
              _py_pytest("tests/test_panel_transforms.py"), 41),
        Suite("server-cat-litmus-offline",
              "server tests/test_cat_litmus_offline_e2e.py", "pytest", SERVER,
              _py_pytest("tests/test_cat_litmus_offline_e2e.py"), 1),
        Suite("server-authored-execution-live-gate",
              "server tests/test_authored_execution_live_gate.py", "pytest",
              SERVER, _py_pytest("tests/test_authored_execution_live_gate.py"), 25),
        Suite("server-authored-tenant-isolation",
              "server tests/test_authored_tenant_isolation.py", "pytest",
              SERVER, _py_pytest("tests/test_authored_tenant_isolation.py"), 5),
        Suite("server-wave2-trust-boundary",
              "server tests/test_wave2_trust_boundary.py", "pytest",
              SERVER, _py_pytest("tests/test_wave2_trust_boundary.py"), 14),
        Suite("server-no-da-imports", "server tests/test_no_da_imports_static.py", "pytest",
              SERVER, _py_pytest("tests/test_no_da_imports_static.py"), 8),
        Suite("server-broker-ledger-schema", "server tests/test_broker_ledger_schema_static.py",
              "pytest", SERVER, _py_pytest("tests/test_broker_ledger_schema_static.py"), 9),
        Suite("server-broker-ledger-runtime", "server tests/test_broker_ledger_schema_runtime.py",
              "pytest", SERVER, _py_pytest("tests/test_broker_ledger_schema_runtime.py"), 6),
        # TCM-01 cost transparency share ledger: hermetic (tmp_path stores), exact count.
        Suite("server-cost-share-ledger", "server tests/test_cost_share_ledger.py",
              "pytest", SERVER, _py_pytest("tests/test_cost_share_ledger.py"), 19),
        # Callback-primary is isolated: it changes completion selection and holds
        # a durable replay ledger, so it must not share another broker suite.
        Suite("server-da-callback", "server tests/test_da_callback.py", "pytest",
              SERVER, _py_pytest("tests/test_da_callback.py"), 15),
        Suite("server-data-lifecycle-matrix", "server tests/test_data_lifecycle_matrix.py", "pytest", SERVER,
              _py_pytest("tests/test_data_lifecycle_matrix.py"), 11),
        Suite("server-aps-callback-adapter", "server tests/test_aps_callback_adapter.py",
              "pytest", SERVER, _py_pytest("tests/test_aps_callback_adapter.py"), 50),
        # P-079 dispatch bind: live dispatch binds the APS WorkItem to its
        # PostgreSQL job row once per attempt, inert while polling is the only
        # completion mode. Hermetic (fake store, fake APS client), exact count.
        Suite("server-broker-aps-workitem-bind", "server tests/test_broker_aps_workitem_bind.py",
              "pytest", SERVER, _py_pytest("tests/test_broker_aps_workitem_bind.py"), 17),
        # P-079 completion producer: offline, flag-off, hermetic (fake store, fake clock), exact count.
        Suite("server-aps-completion-producer", "server tests/test_aps_completion_producer.py",
              "pytest", SERVER, _py_pytest("tests/test_aps_completion_producer.py"), 32),
        # --- modules that were registered in NO suite at all --- #
        # These 19 files existed in server/tests and ran nowhere: not in this
        # runner, not in any directory-target suite. A "*_postgres" name is not
        # a reason to leave one out -- none of them gate at module level, so
        # each carries offline structural tests that simply never ran. Every
        # floor below is the EXECUTED count measured on a host with no DATABASE_URL,
        # so the gate is honest about what it proves on a DB-less checkout, and
        # every environmental skip is named rather than tolerated.
        Suite("server-agent-metering-hook", "server tests/test_agent_metering_hook.py",
              "pytest", SERVER, _py_pytest("tests/test_agent_metering_hook.py"), 2),
        Suite("server-broker-migration-static", "server tests/test_broker_migration_static.py",
              "pytest", SERVER, _py_pytest("tests/test_broker_migration_static.py"), 6),
        Suite("server-canonical-worker-deploy-contract",
              "server tests/test_canonical_worker_deploy_contract.py", "pytest", SERVER,
              _py_pytest("tests/test_canonical_worker_deploy_contract.py"), 3),
        Suite("server-catalog-digest-boundary", "server tests/test_catalog_digest_boundary.py",
              "pytest", SERVER, _py_pytest("tests/test_catalog_digest_boundary.py"), 2),
        Suite("server-customization-store-scaling",
              "server tests/test_customization_store_scaling.py", "pytest", SERVER,
              _py_pytest("tests/test_customization_store_scaling.py"), 3),
        Suite("server-deployment-source-identity",
              "server tests/test_deployment_source_identity.py", "pytest", SERVER,
              _py_pytest("tests/test_deployment_source_identity.py")
              + ["tests/test_dockerfile_app_version.py"], 14),
        Suite("server-deployment-identity",
              "server tests/test_deployment_identity.py", "pytest", SERVER,
              _py_pytest("tests/test_deployment_identity.py"), 12),
        # Registered WITH the file, per the #29 fix-then-register rule: an
        # unregistered suite runs nowhere, and a deploy-safety gate that runs
        # nowhere is exactly the advisory this one exists to replace. Floor 52 =
        # 6 unparametrized tests + 4 parametrizations over the 9 evaluable
        # task-local state paths (36) + 1 selector test over the single
        # selector-guarded path + 9 over the hand-declared defaults the
        # expression evaluator cannot read. Measured on this tree 2026-08-13.
        # The floor moves with the ledger: each new evaluable path adds 4, each
        # hand-declared one adds 1.
        Suite("server-task-local-state-authority",
              "server tests/test_task_local_state_authority_gate.py", "pytest", SERVER,
              _py_pytest("tests/test_task_local_state_authority_gate.py"), 52),
        Suite("server-emf-metrics-stream", "server tests/test_emf_metrics_stream.py",
              "pytest", SERVER, _py_pytest("tests/test_emf_metrics_stream.py"), 1),
        # Every case is hermetic and unconditional (no skipif, no DB, no
        # subprocess), so the count is the same on every runner.
        # 11 -> 23 on 2026-08-13, MEASURED. 11 was 4 tests + the 7 parametrized
        # cases of the unusable-reading test, correct when it was written at 5
        # test defs and one parametrize; #233 grew the file to 9 defs and two
        # parametrizes for the environment dimension and left the floor alone,
        # so 12 of the 23 cases could have vanished under a green gate.
        Suite("server-submit-latency-metric",
              "server tests/test_submit_latency_metric.py", "pytest", SERVER,
              _py_pytest("tests/test_submit_latency_metric.py"), 23),
        Suite("server-ops-metrics", "server tests/test_ops_metrics.py", "pytest",
              SERVER, _py_pytest("tests/test_ops_metrics.py"), 22),
        Suite("server-unit-economics-ops",
              "server tests/test_unit_economics_ops.py", "pytest", SERVER,
              _py_pytest("tests/test_unit_economics_ops.py"), 5),  # +1 org attribution
        Suite("platform-org-invitations", "platform single-use org invitations", "pytest",
              REPO_PARENT, _py_pytest(f"{repo_name}/platform/tests/test_org_invitations.py"), 30,
              uses_database=True, database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",)),
        Suite("platform-native-service-binding", "platform pinned native service binding", "pytest",
              REPO_PARENT, _py_pytest(f"{repo_name}/platform/tests/test_native_service_binding.py"), 8,
              uses_database=True, database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",)),
        # Explicit file target keeps 19 pure tests running without DATABASE_URL.
        Suite("platform-tenant-cost-store", "platform tenant cost ledger and add-on settings", "pytest",
              REPO_PARENT, _py_pytest(f"{repo_name}/platform/tests/test_tenant_cost_store.py"), 19,
              uses_database=True, database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",)),
        Suite("platform-aps-cost-sync", "platform APS broker cost ledger adapter", "pytest",
              REPO_PARENT, _py_pytest(f"{repo_name}/platform/tests/test_aps_cost_sync.py"), 14,
              uses_database=True, database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",)),
        Suite("platform-billing-statement", "platform price book and monthly billing statement", "pytest",
              REPO_PARENT, _py_pytest(f"{repo_name}/platform/tests/test_billing_statement.py"), 53,
              uses_database=True, database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",)),
        Suite("platform-addon-settings-api", "platform add-on settings and billing statement feed", "pytest",
              REPO_PARENT, _py_pytest(f"{repo_name}/platform/tests/test_addon_settings_api.py"), 30,
              uses_database=True, database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",)),
        Suite("server-e2b-cost-meter", "server tests/test_e2b_cost_meter.py", "pytest",
              SERVER, _py_pytest("tests/test_e2b_cost_meter.py"), 34),
        Suite("server-free-allowance", "server tests/test_free_allowance.py", "pytest",
              SERVER, _py_pytest("tests/test_free_allowance.py"), 36),
        # Ops usage scoreboard (M6). Registered WITH the file, per the #29
        # fix-then-register rule. Both files are hermetic -- every authority is
        # monkeypatched, no DB, no subprocess, no skipif -- so these floors are
        # the exact count on every runner, not a cross-environment minimum.
        # Measured on this tree 2026-09-01: 4 and 3.
        # test_ops_operator_boundary.py had NEVER been registered, so the
        # browser-credential boundary it guards ran nowhere in PR CI; it is
        # registered here because the scoreboard join changed the row shape it
        # pins, and an unpinned shape is how the drift began.
        Suite("server-ops-usage-scoreboard",
              "server tests/test_ops_usage_scoreboard.py", "pytest", SERVER,
              _py_pytest("tests/test_ops_usage_scoreboard.py"), 4),
        Suite("server-ops-operator-boundary",
              "server tests/test_ops_operator_boundary.py", "pytest", SERVER,
              _py_pytest("tests/test_ops_operator_boundary.py"), 3),
        # The other half of the scoreboard's honesty: the swallowed OSError in
        # agent_ledger that the join above could not see through. Covers the two
        # surfaces #865 did not own -- GET /api/usage's agent block and the ops
        # per-tenant rollup -- in both directions (unreadable -> unknown,
        # ABSENT -> a real zero). Measured on this tree 2026-09-01: 8.
        Suite("server-agent-ledger-unreadable",
              "server tests/test_agent_ledger_unreadable.py", "pytest", SERVER,
              _py_pytest("tests/test_agent_ledger_unreadable.py"), 8),
        # P2 telemetry (waves A + B). Floors are the measured local executed
        # counts on 2026-08-04; neither file was registered when it landed,
        # which made the whole telemetry suite invisible to PR CI (review
        # #426 round-2 blocker).
        # 20 -> 24: the anonymous client.exception row (a JS failure on a page
        # that has no principal yet) plus the three label-schema tests.
        # 24 -> 26: the mixed-version pair. A client older than this release
        # emits a 1-to-10-digit component_stack_hash, and the door has to keep
        # it while refusing the same width in the digests that are new here.
        Suite("server-telemetry", "server tests/test_telemetry.py", "pytest",
              SERVER, _py_pytest("tests/test_telemetry.py"), 26),
        Suite("server-telemetry-emits", "server tests/test_telemetry_emits.py", "pytest",
              SERVER, _py_pytest("tests/test_telemetry_emits.py"), 10),
        # The client.exception label vocabulary is mirrored BY HAND across
        # web/src/telemetry.js and routers/telemetry.py, and drift there is
        # silent (a class degrades to "Other" rather than failing). This is
        # the freeze, in the same spirit as server-auth-vocab-freeze.
        # 7 -> 9: the freeze's own parser is now proven able to FAIL (it read
        # single-quoted names only, so a double-quoted class was invisible to
        # it), and the component_stack_hash compat pair is frozen too.
        Suite("server-client-exception-vocab-freeze",
              "server tests/test_client_exception_vocab_freeze.py", "pytest",
              SERVER, _py_pytest("tests/test_client_exception_vocab_freeze.py"), 9),
        # Floor 13, re-measured 2026-07-27. The 12 was measured when this suite
        # was registered (bd4606c, 2026-07-24), a day before 5495b81 added
        # test_required_platform_rejects_missing_shared_mutation_fence. The floor
        # is a MINIMUM across runners, so it was checked on both before moving:
        # neither this file nor server/tests/conftest.py gates on OS, DATABASE_URL
        # or any other environment, and the Linux test-gate runner reports the
        # same 13 executed / 0 skipped as an operator box (runs 30251486524 and
        # 30250680397). Left at 12 the suite passed with a standing drift note,
        # so the next test added here could have vanished behind it unnoticed.
        # Add 25 production env-shape boot cases to the 13 startup cases.
        Suite("server-platform-postgres-startup",
              "server PostgreSQL startup and production env-shape boot", "pytest", SERVER,
              _py_pytest("tests/test_platform_postgres_startup.py") +
              ["tests/test_production_env_shape_boot.py"], 38),
        # Floor 35: 7 unparametrized tests + (2 + 5 + 3 + 2 + 9 + 3 + 4) parametrized cases.
        Suite("server-boot-probe-implicit-constraints",
              "server boot probe pending implicit constraints", "pytest", SERVER,
              _py_pytest("tests/test_boot_probe_implicit_constraints.py"), 35),
        # Floor 46, re-measured 2026-08-07 after merging origin/main. THE MERGE
        # IS WHY THIS LINE NEEDS READING TWICE: this branch raised it 43 -> 45
        # for two new cases, main separately added
        # test_the_image_asserts_its_own_reconcilers_at_build_time to the same
        # file without raising it, and git auto-merged the two edits to 45 with
        # no conflict. The suite executes 46. A floor left silently one low is
        # precisely the drift this comment exists to prevent, so it is
        # re-MEASURED here rather than inferred from either side of the merge.
        # It sat at 7 while the suite executed 41, which is the exact hazard the
        # note at the top of this list describes: a low floor PASSes with an
        # "(executed-count drift: ...)" note, so 34 of these could have vanished
        # and the gate would still have reported green. Raising it with the
        # tests, in the same commit, is what keeps that from happening again.
        # 48 is safe on every runner because the suite is fully static -- it
        # reads files and parses AST, and carries no skipif, pytest.skip or
        # importorskip at all, so there is no environment where it executes
        # fewer. That is also why it needs no allowed_skip_reasons.
        # 46 -> 48 on 2026-08-07 with the two tests that extend the build-time
        # script-survival guard to Dockerfile.canonical-worker/broker/harness.
        # They read the repository tree (harness/scripts/) as well as file text,
        # which does not change the reasoning above: a checkout always has it,
        # and its absence would fail LOUD rather than skip.
        # 48 -> 49 on 2026-08-13, re-MEASURED. That 2026-08-07 commit added
        # THREE tests to this file (19 -> 22 defs) and raised the floor by two,
        # so it landed one low -- the same one-low shape the paragraph above
        # documents, from the same kind of arithmetic rather than a merge.
        Suite("server-postgres-container-wiring",
              "server tests/test_postgres_container_wiring.py", "pytest", SERVER,
              _py_pytest("tests/test_postgres_container_wiring.py"), 49),
        # Offline restore coverage always runs. The one real PostgreSQL case is
        # separately enforced by upload-authority-postgres.yml and is the only
        # allowed skip on the hermetic test-gate runner.
        Suite("server-version-restore", "server tests/test_version_restore.py",
              "pytest", SERVER, _py_pytest("tests/test_version_restore.py"), 26,
              allowed_skip_reasons=(
                  r"PostgreSQL restore proof requires the EXPLICIT opt-in "
                  r"LEAF_RESTORE_PG_PROOF_DB \(a disposable database URL\)\. "
                  r"A generic ambient DATABASE_URL must never trigger this test: "
                  r"it applies every repository migration and leaves randomized "
                  r"manifest, version, and checkout rows behind, which would mutate "
                  r"a staging or production database whose URL happens to be in the "
                  r"environment\.",)),
        # Orphaned version blobs (2026-10-01, sf-store-orphan-version-adopt): a legacy write whose
        # manifest save failed after its blob landed no longer blocks the drawing. Identical bytes
        # are adopted, different bytes take the next free slot under the checkout guard (bounded
        # at 1000), a backend with no cross-process lock keeps the refusal, and no version blob
        # is ever written over. Hermetic (in-memory and tmp_path stores), nothing skipped; the
        # floor is the exact count on purpose.
        # COUNTED: 16 unparametrized tests + 27 parametrized cases (12 functions) = 43.
        Suite("server-store-orphan-version-adopt",
              "server tests/test_store_orphan_version_adopt.py", "pytest", SERVER,
              _py_pytest("tests/test_store_orphan_version_adopt.py"), 43),
        Suite("server-agent-gate-postgres", "server tests/test_agent_gate_postgres.py",
              "pytest", SERVER, _py_pytest("tests/test_agent_gate_postgres.py"), 14,
              uses_database=True, database_skip_reasons=(r"DATABASE_URL is not set",)),
        Suite("server-agent-ops-postgres", "server tests/test_agent_ops_postgres.py",
              "pytest", SERVER, _py_pytest("tests/test_agent_ops_postgres.py"), 6,
              uses_database=True, database_skip_reasons=(r"DATABASE_URL is not set",)),
        Suite("server-broker-demo-guard", "server tests/test_broker_demo_guard.py",
              "pytest", SERVER, _py_pytest("tests/test_broker_demo_guard.py"), 413),
        Suite("server-broker-pg-store", "server tests/test_broker_pg_store.py",
              "pytest", SERVER, _py_pytest("tests/test_broker_pg_store.py"), 58,
              uses_database=True, database_skip_reasons=(r"DATABASE_URL is not configured",)),
        Suite("server-broker-usage-postgres", "server tests/test_broker_usage_postgres.py",
              "pytest", SERVER, _py_pytest("tests/test_broker_usage_postgres.py"), 4),
        Suite("server-guest-caps-postgres", "server tests/test_guest_caps_postgres.py",
              "pytest", SERVER, _py_pytest("tests/test_guest_caps_postgres.py"), 11,
              uses_database=True, database_skip_reasons=(
                  r"DATABASE_URL is required for PostgreSQL concurrency tests",)),
        Suite("server-jobs-callbacks-postgres",
              "server tests/test_jobs_callbacks_postgres.py", "pytest", SERVER,
              _py_pytest("tests/test_jobs_callbacks_postgres.py"), 1,
              uses_database=True, database_skip_reasons=(
                  r"DATABASE_URL is required for PostgreSQL job tests",)),
        # No allowed_skip_reasons ON PURPOSE. This suite proves the terminal write
        # and its platform mirror share one transaction, using a fake connection
        # rather than DATABASE_URL, so every test must execute on every runner. A
        # skip here means the atomicity guarantee went unchecked.
        Suite("server-jobs-terminal-mirror-atomic",
              "server tests/test_jobs_terminal_mirror_atomic.py", "pytest", SERVER,
              _py_pytest("tests/test_jobs_terminal_mirror_atomic.py"), 5),
        # The SQLite half of the same guarantee. No allowed_skip_reasons for the same
        # reason: the platform boundary is faked at _update_by_spine, never DATABASE_URL,
        # so every test must execute on every runner. A skip here means an undelivered
        # mirror could silently go back to being lost.
        Suite("server-jobs-terminal-mirror-durable",
              "server tests/test_jobs_terminal_mirror_durable.py", "pytest", SERVER,
              _py_pytest("tests/test_jobs_terminal_mirror_durable.py"), 14),
        # Floor 13, re-measured after main added four offline tests. It was 9 when
        # this suite was first registered; leaving it there would have let all
        # four of main's new tests disappear without reddening the gate.
        Suite("server-session-store-postgres", "server tests/test_session_store_postgres.py",
              "pytest", SERVER, _py_pytest("tests/test_session_store_postgres.py"), 13,
              uses_database=True, database_skip_reasons=(
                  r"PostgreSQL integration test requires explicit DATABASE_URL",)),
        # The one module in the 19 with NO offline coverage: every test needs a
        # live DB. Registering it plain would report "1 skipped" as a PASS -- the
        # exact vacuous-green this gate exists to stop -- so it is db_gated and
        # reports an explicit SKIP row until a DB is reachable, then executes.
        Suite("server-ops-metrics-pg", "server tests/test_ops_metrics_pg.py", "pytest",
              SERVER, _py_pytest("tests/test_ops_metrics_pg.py"), 1, db_gated=True),
        # The gate a LEAF_SESSIONS_STORE promotion out of dual_write_shadow will
        # rest on. Floor is the OFFLINE EXECUTED count (46, measured): the other
        # 41 need a live database and are skip-gated (87 collected), and a floor
        # of 87 would red-fail every runner without DATABASE_URL. Re-measured
        # after six review rounds added offline cases -- a floor left at 15
        # would let most of them vanish and still report green, which is the
        # exact hazard the note at the top of this list describes.
        # upload-authority-postgres.yml asserts separately that the live half
        # did not skip THERE, so the two together cover both environments.
        Suite("server-reconcile-sessions-authority",
              "server tests/test_reconcile_sessions_authority.py", "pytest",
              SERVER, _py_pytest("tests/test_reconcile_sessions_authority.py"), 46,
              uses_database=True, database_skip_reasons=(
                  r"PostgreSQL integration test requires explicit DATABASE_URL",)),
        # Floor 8, re-measured when the session_annex dependency was added. It
        # was 7; the earlier added case is the one that stops an inferred default
        # default from being re-labelled as an observed setting, so letting it
        # vanish silently would retire the guard and still report green. Moves
        # in lockstep with the assertion in scripts/test_gate_runner.py.
        Suite("server-sip-r3a-graph", "server canonical Solar graph adapter", "pytest", SERVER,
              _py_pytest("tests/test_sip_r3a_graph.py"), 24),
        Suite("server-sip-r3b-tools", "server canonical Solar tool chain", "pytest", SERVER,
              _py_pytest("tests/test_sip_r3b_tools.py"), 26,
              uses_database=True, db_gated=True, database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",)),
        Suite("platform-sip-r3b-tools", "platform canonical Solar tool publication", "pytest",
              REPO / "platform", _py_pytest("tests/test_sip_r3b_tools.py"), 7,
              uses_database=True, db_gated=True, database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",)),
        # sip-r3b-2: deterministic string and equipment creation; planned acceptance counts.
        Suite("server-sip-r3b-chain", "server canonical Solar deterministic creation",
              "pytest", SERVER, _py_pytest("tests/test_sip_r3b_chain.py"), 12),
        Suite("platform-sip-r3b-chain", "platform canonical Solar deterministic creation",
              "pytest", REPO / "platform",
              _py_pytest("tests/test_sip_r3b_chain.py"), 6,
              uses_database=True, db_gated=True,
              database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",
              )),
        Suite("platform-sip-r3a-graph", "platform canonical Solar graph publication", "pytest",
              REPO / "platform", _py_pytest("tests/test_sip_r3a_graph.py"), 10,
              uses_database=True, db_gated=True, database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",)),
        # Floor 4: the canonical worker image carries the Solar graph adapter's dependencies,
        # da/ and the packaged schema, the release manifest fingerprints both copy roots, and
        # the import gate judges every import by the file it resolves to.
        Suite("server-sip-r4-runtime", "server canonical Solar worker runtime", "pytest", SERVER,
              _py_pytest("tests/test_sip_r4_runtime.py"), 4),
        Suite("server-sip-r4-jobs", "server durable canonical Solar graph jobs",
              "pytest", SERVER, _py_pytest("tests/test_sip_r4_jobs.py"), 26),
        Suite("server-sip-r5-policy", "server canonical Solar admission policy",
              "pytest", SERVER, _py_pytest("tests/test_sip_r5_policy.py"), 15),
        Suite("server-text-match", "server constant-time text comparison that never raises",
              "pytest", SERVER, _py_pytest("tests/test_text_match.py"), 11),
        Suite("server-text-match-request-sites",
              "six request-fed comparisons refuse non-ASCII text instead of raising",
              "pytest", SERVER, _py_pytest("tests/test_text_match_request_sites.py"), 12),
        Suite("server-text-match-operator-sites",
              "server operator callback comparisons refuse non-ASCII text",
              "pytest", SERVER, _py_pytest("tests/test_text_match_operator_sites.py"), 21),
        Suite("server-sip-r5-routes", "server canonical Solar admission and catalog routes",
              "pytest", SERVER, _py_pytest("tests/test_sip_r5_routes.py"), 18),
        Suite("platform-sip-r5-admission", "platform Solar HTTP admission and settlement",
              "pytest", REPO / "platform", _py_pytest("tests/test_sip_r5_admission.py"), 4,
              uses_database=True, db_gated=True,
              database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",
              )),
        Suite("server-sip-r6-read", "server project Solar reads",
              "pytest", SERVER, _py_pytest("tests/test_sip_r6_read.py"), 6),
        Suite("server-sip-r6-artifacts", "server project Solar artifacts",
              "pytest", SERVER, _py_pytest("tests/test_sip_r6_artifacts.py"), 6),
        Suite("server-sip-r6-routes", "server project Solar output routes",
              "pytest", SERVER, _py_pytest("tests/test_sip_r6_routes.py"), 15),
        Suite("platform-sip-r6-outputs", "platform project Solar output authority",
              "pytest", REPO / "platform", _py_pytest("tests/test_sip_r6_outputs.py"), 4,
              uses_database=True, db_gated=True,
              database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",
              )),
        Suite("server-w1c-solve-proposal-postgres", "server canonical Solar proposal PostgreSQL",
              "pytest", SERVER, _py_pytest("tests/test_w1c_solve_proposal_postgres.py"), 8,
              uses_database=True, db_gated=True,
              database_skip_reasons=(r"PostgreSQL integration test requires DATABASE_URL",)),
        Suite("server-w1c-commit-solve-postgres", "server canonical Solar commit PostgreSQL",
              "pytest", SERVER, _py_pytest("tests/test_w1c_commit_solve_postgres.py"), 6,
              uses_database=True, db_gated=True,
              database_skip_reasons=(r"PostgreSQL integration test requires DATABASE_URL",)),
        Suite("platform-sip-w1c-exchange", "platform Solar solve proposal exchange custody",
              "pytest", REPO / "platform",
              _py_pytest("tests/test_sip_w1c_exchange.py"), 26,
              uses_database=True, db_gated=True,
              database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",
              )),
        Suite("platform-sip-r14-exchange", "platform Solar sizing exchange custody",
              "pytest", REPO / "platform",
              _py_pytest("tests/test_sip_r14_exchange.py"), 31,
              uses_database=True, db_gated=True,
              database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",
              )),
        Suite("platform-sip-r14-sizing", "platform canonical Solar sizing chain",
              "pytest", REPO / "platform",
              _py_pytest("tests/test_sip_r14_sizing.py"), 10,
              uses_database=True, db_gated=True,
              database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",
              )),
        Suite("platform-sip-r4-jobs", "platform atomic Solar graph jobs",
              "pytest", REPO / "platform", _py_pytest("tests/test_sip_r4_jobs.py"), 14,
              uses_database=True, db_gated=True,
              database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",
              )),
        Suite("platform-sip-r2-publication", "platform fenced canonical publication", "pytest",
              REPO / "platform", _py_pytest("tests/test_sip_r2_publication.py"), 17,
        uses_database=True, db_gated=True, database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",)),
        Suite("platform-project-editor-publication", "platform project editor canonical publication", "pytest",
              REPO / "platform", _py_pytest("tests/test_project_editor_publication.py"), 14,
              uses_database=True),
        Suite("server-project-drawing-editor", "server project editor custody and disposable PG authority", "pytest",
              SERVER, _py_pytest("tests/test_project_drawing_editor.py"), 25, uses_database=True),
        Suite("server-project-editor-upload-source", "server original DXF custody before ready", "pytest",
              SERVER, _py_pytest("tests/test_project_editor_upload_source.py"), 3, uses_database=True),
        Suite("server-sip-r2-publication", "server canonical publication readback", "pytest",
              SERVER, _py_pytest("tests/test_sip_r2_publication.py"), 10),
        Suite("server-sip-r1-context", "server canonical project context", "pytest",
              SERVER, _py_pytest("tests/test_sip_r1_context.py"), 22),
        Suite("server-sip-r1-routes", "server project drawing checkout routes", "pytest",
              SERVER, _py_pytest("tests/test_sip_r1_routes.py"), 18),
        Suite("server-c1a-project-read", "server tests/test_project_scoped_read_tool.py", "pytest", SERVER, _py_pytest("tests/test_project_scoped_read_tool.py"), 49),
        Suite("platform-sip-r1-checkout", "platform canonical drawing checkouts", "pytest",
              REPO / "platform", _py_pytest("tests/test_sip_r1_checkout.py"), 12,
              db_gated=True, allowed_skip_reasons=(r"platform DB unreachable(?:: .+)?",)),
        Suite("server-postgres-authority-inventory",
              "server tests/test_postgres_authority_inventory_contract.py", "pytest",
              SERVER, _py_pytest("tests/test_postgres_authority_inventory_contract.py"), 9),
        # The drained upload-marker reconciler (P-076 residual). Fully offline:
        # an injected in-memory store stands in for PostgreSQL, so nothing
        # skips and the floor is the exact count, 60 (14 functions; the refusal
        # matrix is 21 cases x dry-run/apply, plus 6 argument refusals). It
        # pins dry-run default, an identical second run, zero writes on every
        # refusal and the inventory's PARTIAL upload coverage claim.
        Suite("reconcile-upload-authority",
              "scripts test_reconcile_upload_authority.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_reconcile_upload_authority.py"), 60),
        # The annex authority the sessions flip strands without. Fully
        # offline: the PostgreSQL halves run against a fake in place of
        # platform.db, so nothing here skips on a no-DB host and the floor
        # is the exact collected count.
        # 27 -> 28 on 2026-08-13, MEASURED. It was never the exact count: the
        # file already had 28 tests when #507 registered it at 27, so the claim
        # above was true of the intent and false of the number.
        Suite("server-session-annex-store",
              "server tests/test_session_annex_store.py", "pytest",
              SERVER, _py_pytest("tests/test_session_annex_store.py"), 28),
        # The regression fence for GitHub secret-scanning alerts #2-#7 (presigned
        # APS reportUrl credentials committed in data/*_receipt.json). Fully
        # offline: it greps the tracked tree, no DB or network. Added alongside
        # the fix rather than after it, so it never becomes a suite that "sat
        # outside the gate entirely" -- see the da-client-credentials note below
        # for what that failure mode looks like when a suite skips registration.
        Suite("server-no-presigned-credentials-tracked",
              "server tests/test_no_presigned_credentials_tracked.py", "pytest",
              SERVER, _py_pytest("tests/test_no_presigned_credentials_tracked.py"), 9),
        # --- da/ (cwd=da) --- #
        Suite("da-store", "da test_store.py", "pytest", DA,
              _py_pytest("test_store.py"), 34),
        Suite("da-multitenant", "da test_multitenant.py", "pytest", DA,
              _py_pytest("test_multitenant.py"), 10),
        Suite("da-aps-concurrency-ramp", "da test_aps_concurrency_ramp.py", "pytest", DA,
              _py_pytest("test_aps_concurrency_ramp.py"), 20),
        Suite("da-store-cross-tenant", "da test_store_cross_tenant.py", "pytest", DA,
              _py_pytest("test_store_cross_tenant.py"), 8),
        # The APS scratch-key collision guard. It shipped with the client.py fix
        # but was NEVER registered here, so it gated nothing: the same defect
        # stayed live in both da/ drivers for as long as the suite "existed".
        # Fully offline — an autouse fixture stubs the credential source and the
        # two APS mint/lookup points, so it needs neither credentials nor
        # network (it used to need both, and only passed on a box holding real
        # APS credentials).
        Suite("da-scratch-key-collision", "da test_scratch_key_collision.py", "pytest", DA,
              _py_pytest("test_scratch_key_collision.py"), 23),
        # Unit tests for da/redact.py, the credential stripper behind the fence
        # above. Fully offline (pure string handling, no APS/network).
        Suite("da-redact", "da test_redact.py", "pytest", DA,
              _py_pytest("test_redact.py"), 13),
        # The ban that keeps a presigned credential out of every COMMITTED
        # *.json under data/. da/redact.py + the drivers' write-time redaction
        # are the fix; this is the gate, and it asserts on the SigV4 query
        # parameters rather than on url shape, because a live credentialed url
        # and a redacted one share a path. Offline (file reads only).
        Suite("da-receipt-no-presigned-urls", "da test_receipt_no_presigned_urls.py",
              "pytest", DA, _py_pytest("test_receipt_no_presigned_urls.py"), 26),
        # Both are fully offline (no APS, no network) but were never registered,
        # so 11 tests sat outside the gate entirely.
        Suite("da-client-credentials", "da test_client_credentials.py", "pytest", DA,
              _py_pytest("test_client_credentials.py"), 6),
        Suite("da-extract-dxf-activity", "da test_extract_dxf_activity.py", "pytest", DA,
              _py_pytest("test_extract_dxf_activity.py"), 5),
        Suite("da-mutation-apply", "da test_mutation_apply.py", "pytest", DA,
              _py_pytest("test_mutation_apply.py"), 24),
        # Windows operator hosts run the non-billable AutoCAD engine canary.
        # Linux CI must still collect the suite and may skip only when the named
        # local AutoCAD runtime or tracked demo DWG is unavailable.
        Suite("da-mutation-apply-accoreconsole",
              "da test_mutation_apply_accoreconsole.py", "pytest", DA,
              _py_pytest("test_mutation_apply_accoreconsole.py"), 3,
              # The canary no longer pins one AutoCAD year: it resolves whichever
              # console is installed and names what it tried when none is. CI has
              # none, so the skip is expected there and its reason now carries the
              # search it performed.
              allowed_skip_reasons=(
                  # These are matched with re.fullmatch, so the pattern must
                  # cover the WHOLE reason, which now names the search it ran.
                  r"no AutoCAD console found; .+",
                  r"(?:LEAF_ACCORECONSOLE resolved|resolved) .+; tracked demo DWG required: .+",
              )),
        # --- executor/ (cwd=REPO ROOT; the instant-execution tree) --- #
        # These ~110 unit tests ran in NO CI workflow: this runner had no
        # executor suite, and build-instant-execution-image.yml's test job runs
        # only the two scripts/ harnesses. That gap let the
        # WeakValueDictionary assignment-lock no-op (fixed in #455) sit
        # undetected until a cryptography bump exposed it locally. One process
        # for the whole tree, unlike the per-file server/ suites: these are
        # hermetic unittest modules (per-test tmp dirs, ephemeral ports, no
        # shared on-disk state or env toggles) authored to co-collect;
        # executor/conftest.py + executor/bench/__init__.py fixed the
        # duplicate-basename collision that used to break exactly that.
        # cwd is the REPO ROOT because test_control_plane.py opens
        # executor/contracts/schemas/*.json relative to it. `-P` (safe path)
        # keeps that cwd OFF sys.path, so the repo's platform/ package cannot
        # shadow the stdlib during pytest plugin import — the window before
        # executor/conftest.py runs and appends the repo root for `executor.*`.
        # Floor 136 is the Windows executed count (142 collected − 2 opt-in
        # Postgres skips − 4 Windows-only environment skips), re-measured
        # 2026-08-07 on this tree.
        # Linux CI executes 140 (the POSIX/chmod/symlink probes run there) and
        # reports upward drift — the same min-across-environments convention
        # as server-customization-adversarial.
        #
        # The previous floor of 111 was set 2026-08-06 by #487 and then drifted
        # 25 tests, so for a day any executor suite could have lost 25 cases
        # without the gate noticing. Only 8 of those are the capacity-sampler
        # work (#512 plus this change); the other 17 landed between #487 and
        # 2026-08-07 without a re-measure. Measured, not computed: edd41b0
        # executed 128 and this tree executes 136.
        # The two PostgreSQL adapter integration tests gate on the suite's own
        # POSTGRES_CONTROL_PLANE_TEST_URL opt-in (never a general
        # DATABASE_URL), so they skip on the hermetic gate by design:
        # allowlisted below rather than db_gated, which would throw away the
        # 100+ DB-free tests on every DB-less runner.
        Suite("executor", "executor unit tests (bootstrap+control-plane+runtime+registry+bench)",
              "pytest", REPO,
              [sys.executable, "-P", "-m", "pytest", "executor", "-q", "--color=no",
               "-r", "s", "-p", "no:cacheprovider"], 136,
              allowed_skip_reasons=(
                  r"set POSTGRES_CONTROL_PLANE_TEST_URL to run the PostgreSQL "
                  r"integration test",
                  r"POSIX CPU timers are unavailable",
                  r"POSIX resource limits are unavailable on Windows",
                  r"Windows chmod semantics do not match Fargate mounts",
                  r"Windows symlink creation can require elevated developer mode",
              )),
        # --- tenant customization control plane (one process per file) --- #
        Suite(
            "server-customization-revision-evolve",
            "server customization revision evolution",
            "pytest",
            SERVER,
            _py_pytest("tests/test_customization_revision_evolve.py"),
            40,
        ),
        Suite("server-customization-authority", "server customization authority", "pytest",
              SERVER, _py_pytest("tests/test_customization_authority.py"), 7),
        Suite("server-customization-store", "server customization store", "pytest",
              SERVER, _py_pytest("tests/test_customization_store.py"), 11),
        # Record 1: durable customization record-fields authority.
        Suite("server-customization-record-fields-store", "server customization record fields store", "pytest",
              SERVER, _py_pytest("tests/test_customization_record_fields_store.py"), 20),
        Suite("server-customization-reconcile", "server customization reconcile", "pytest",
              SERVER, _py_pytest("tests/test_customization_reconcile.py"), 8),
        Suite("server-customization-contract", "server customization contract freeze", "pytest",
              SERVER, _py_pytest("tests/test_customization_contract_freeze.py"), 8),
        Suite("server-customization-runtime", "server customization runtime", "pytest",
              SERVER, _py_pytest("tests/test_customization_runtime.py"), 79),
        Suite("server-customization-postgres-contract",
              "server customization PostgreSQL contract", "pytest",
              SERVER, _py_pytest("tests/test_customization_postgres_contract.py"), 11),
        # Holds both halves of a refusal: the cause reaches the operator log, and
        # never the tenant's response body.
        Suite("server-customization-refusal-observability",
              "server customization refusal observability", "pytest",
              SERVER, _py_pytest("tests/test_customization_refusal_observability.py"), 42),
        # The two OS-file-lock probes are skipif(fcntl is None): they EXECUTE on
        # the Linux CI runner and skip only on a Windows operator box. Named here
        # so a Windows run stays green without the fail-closed skip rule having to
        # tolerate an unnamed reason.
        # Floor is 17, the count that executes on Windows (19 collected, minus the
        # two fcntl-gated lock probes). Linux CI executes all 19 and reports drift.
        # The old floor of 5 let 12 tests vanish and still call the suite green.
        # RESIDUAL, deliberately not closed here: the allowlist is not
        # OS-conditional, so a Linux runner that somehow lacked fcntl would skip
        # the two lock probes and still clear 16. Catching that needs per-OS suite
        # config the runner does not have today.
        Suite("server-customization-adversarial", "server customization adversarial", "pytest",
              SERVER, _py_pytest("tests/test_customization_adversarial.py"), 17,
              allowed_skip_reasons=(r"POSIX advisory locking only",)),
        Suite("server-customization-publish-recovery", "server customization publish recovery", "pytest",
              SERVER, _py_pytest("tests/test_customization_publish_recovery.py"), 1),
        # A lost or stale publish must end SUPERSEDED (terminal) instead of holding
        # the tenant's single PUBLISHING slot; stale-base additions refuse before the
        # confirmation is consumed. Floor 5 = the executed count (one parametrized).
        Suite("server-customization-publish-conflict", "server customization publish conflict", "pytest",
              SERVER, _py_pytest("tests/test_customization_publish_conflict.py"), 5),
        # Async stage queue: reservation/lease/worker semantics AND the terminal
        # failure-visibility guards (a harness-answered job failure must FAIL the
        # change set on attempt 1 with the harness's reason readable from stage
        # status). Was never registered, so none of it ran in CI.
        Suite("server-customization-async-stage", "server customization async stage", "pytest",
              SERVER, _py_pytest("tests/test_customization_async_stage.py",
                                 "tests/test_publish_backfill_base.py"), 101),
        Suite("server-customization-stage-grants", "server customization stage grants", "pytest",
              SERVER, _py_pytest("tests/test_customization_stage_grants.py"), None),
        Suite("server-build-stage-authority", "server build-scoped stage authority", "pytest",
              SERVER, _py_pytest("tests/test_build_stage_authority.py"), None),
        Suite("server-author-stage-status", "server author stage status", "pytest",
              SERVER, _py_pytest("tests/test_author_stage_status.py"), 41),
        Suite("server-customization-stage-recovery",
              "server customization stage recovery", "pytest",
              SERVER, _py_pytest("tests/test_customization_stage_recovery.py")
              + ["tests/test_c02_same_job_recovery.py", "tests/test_customization_failed_build_retry.py"], 55),
        Suite("server-platform-release-policy", "server platform release policy", "pytest",
              SERVER, _py_pytest("tests/test_platform_release_policy.py"), 14),
        # --- operator control plane (cwd=server): each file its OWN process --- #
        #
        # REGISTERED 2026-08-29. Until this block, server/tests/test_operator_*.py
        # ran in NO CI workflow and NO Suite here -- 16 files, 271 tests, the
        # entire operator control-plane contract (production unreachability,
        # the egress boundary, authority and principals, the worker boundary),
        # invisible to PR CI. Three separate pins rotted through that hole
        # before anyone noticed: PR #746 mounted POST /api/operator/worker/cancel
        # without amending the route pin, #810 changed agent_policy.json without
        # re-pinning its content SHA, and #680 retired the production deploy's
        # two-person rule without updating the two O5 workflow-string pins.
        # #815 found the same hole from the other side: the fastapi 0.110
        # _IncludedRouter reshape had silently blinded the route walk to 6 of
        # 204 leaves, and CI was green throughout.
        #
        # FLOORS ARE MEASURED, not collected: one run of all 16 files on
        # 2026-08-29 (237 passed, 34 skipped, 0 failed), per-file executed
        # counts taken from its junit XML. Every one of the 34 skips carries
        # the SAME reason -- LEAF_OPERATOR_TEST_DATABASE_URL unset -- and no
        # workflow in this repo sets that variable, so CI executes exactly
        # these counts too. Suites with no skip machinery in their file get an
        # EMPTY skip allowlist, so any future environment-gated skip FAILS the
        # suite rather than quietly eroding its count.
        Suite("server-operator-authority",
              "server tests/test_operator_authority.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_authority.py"), 7,
              allowed_skip_reasons=(r"LEAF_OPERATOR_TEST_DATABASE_URL not set",)),
        Suite("server-operator-credential-rotate",
              "server tests/test_operator_credential_rotate.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_credential_rotate.py"), 19,
              allowed_skip_reasons=(r"LEAF_OPERATOR_TEST_DATABASE_URL not set",)),
        Suite("server-operator-egress-boundary",
              "server tests/test_operator_egress_boundary.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_egress_boundary.py"), 27),
        Suite("server-operator-external-router-contract",
              "server tests/test_operator_external_router_contract.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_external_router_contract.py"), 33),
        Suite("server-operator-external-write",
              "server tests/test_operator_external_write.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_external_write.py"), 22,
              allowed_skip_reasons=(r"LEAF_OPERATOR_TEST_DATABASE_URL not set",)),
        Suite("server-operator-identity-bindings",
              "server tests/test_operator_identity_bindings.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_identity_bindings.py"), 12),
        Suite("server-operator-identity-bindings-auth-contract",
              "server tests/test_operator_identity_bindings_auth_contract.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_identity_bindings_auth_contract.py"), 16),
        Suite("server-operator-integration-drills",
              "server tests/test_operator_integration_drills.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_integration_drills.py"), 4),
        Suite("server-operator-overlay-runbook",
              "server tests/test_operator_overlay_runbook.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_overlay_runbook.py"), 11,
              allowed_skip_reasons=(r"LEAF_OPERATOR_TEST_DATABASE_URL not set",)),
        Suite("server-operator-principals",
              "server tests/test_operator_principals.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_principals.py"), 3,
              allowed_skip_reasons=(r"LEAF_OPERATOR_TEST_DATABASE_URL not set",)),
        Suite("server-operator-principals-static",
              "server tests/test_operator_principals_static.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_principals_static.py"), 4),
        Suite("server-operator-production-unreachable",
              "server tests/test_operator_production_unreachable.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_production_unreachable.py"), 25),
        Suite("server-operator-runbooks",
              "server tests/test_operator_runbooks.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_runbooks.py"), 15,
              allowed_skip_reasons=(r"LEAF_OPERATOR_TEST_DATABASE_URL not set",)),
        Suite("server-operator-secret-broker",
              "server tests/test_operator_secret_broker.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_secret_broker.py"), 31),
        Suite("server-operator-stage-release",
              "server tests/test_operator_stage_release.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_stage_release.py"), 22,
              allowed_skip_reasons=(r"LEAF_OPERATOR_TEST_DATABASE_URL not set",)),
        Suite("server-operator-vocab-freeze",
              "server tests/test_operator_vocab_freeze.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_vocab_freeze.py"), 13),
        Suite("server-operator-worker-boundary",
              "server tests/test_operator_worker_boundary.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_worker_boundary.py"), 12),
        Suite("server-operator-worker-cancel",
              "server tests/test_operator_worker_cancel.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_worker_cancel.py"), 10),
        Suite("server-operator-worker-router-contract",
              "server tests/test_operator_worker_router_contract.py", "pytest",
              SERVER, _py_pytest("tests/test_operator_worker_router_contract.py"), 21),
        # --- platform (cwd=repo parent; DB-gated) --- #
        # Floor 236 is a MEASURED, GREEN, pristine-database baseline: 236
        # passed, 0 skipped, 0 failed, pytest exit 0, taken 2026-07-27 against
        # PostgreSQL 16.14 from this suite's registered cwd (the repo parent,
        # target <repo_name>/platform/tests) and reproduced on a second freshly
        # created database. It supersedes the 234 measured earlier the same day
        # (this branch adds exactly two tests), 199 (2026-07-25, PostgreSQL 17) and
        # the interim 223, which was only 199 plus the 24 cases one new file
        # added -- deliberately NOT a clean baseline, so it left an 11-test gap
        # between the floor and the real count. Losing 1 to 10 tests printed
        # only an "(executed-count drift)" note; losing exactly 11 printed
        # NOTHING, because coverage_verdict returns with no note once executed
        # == expected. That gap is now zero: the floor IS the count, so losing
        # any single test trips "executed-count regression" instead.
        # Collected and executed are both 236 because every skip path under
        # platform/tests is gated on the DB being unconfigured -- on a reachable
        # DB nothing skips, so a green run executes everything collected. The
        # empty skip allowlist does not prevent skips; it makes any skip FAIL
        # the suite, which is what keeps that property honest rather than
        # letting a future environment-gated skip erode the count quietly.
        # Re-baselining needs a PRISTINE database, not just a reachable one.
        # Several tests bind fixed external subjects (e.g. "auth0|1b-cross-org")
        # that are unique per tenant, so a second run against the same database
        # fails on the first run's rows instead of measuring anything.
        # The session timezone no longer changes this measurement. It used to:
        # off UTC, 4 test_signing.py cases failed `payload_mismatch` because
        # verify_signature re-derived signedAt as row["signed_at"].isoformat()
        # from a TIMESTAMPTZ, and the same instant renders differently under a
        # non-UTC session. That is fixed in signing.py (the re-derivation
        # normalizes to UTC first) and pinned by
        # test_signature_verifies_when_the_reader_session_is_not_utc, which
        # forces a non-UTC session itself rather than trusting the ambient one.
        # The WRITE side is canonicalized too: _now() converts a caller-supplied
        # `now=` to UTC, so the signed rendering cannot disagree with the one
        # verification re-derives; pinned by
        # test_signature_verifies_when_countersigned_with_a_non_utc_now.
        # 247 was measured both ways -- TimeZone=America/Chicago and UTC.
        # The GitHub test-gate workflow is hermetic, so there run_suite returns
        # SKIP with "platform DB unreachable" before any executed-count check.
        # Native CI (.codebuild/ci.sh) starts a fresh PostgreSQL per build and
        # sets LEAF_GATE_REQUIRE_DATABASE=1, so this floor IS enforced there
        # against a pristine database, and an unreachable DB is a FAIL row.
        Suite("platform", "platform/tests (Postgres)", "pytest", REPO_PARENT,
              # sip-r3b-1 adds seven canonical Solar publication rows.
              # sip-r3b-2 adds six deterministic creation rows.
              # sip-r5b adds four Solar HTTP admission rows.
              # 2026-10-10: sip-r6 adds four canonical Solar output rows (312 -> 316).
              # 2026-10-11: sip-r3c adds six multi-add PostgreSQL rows (316 -> 322).
              # 2026-10-11: sip-r3d adds six conductor PostgreSQL rows (322 -> 328).
              # 2026-10-13: R3e-2 adds six to the measured 1162-row PostgreSQL baseline.
              # 2026-10-13: R14-E adds ten sizing rows; measured 1178 passing on PostgreSQL.
              platform_argv, 558, db_gated=True,
              # Transfer the old 1205 floor's 647 dedicated/static cases to
              # their owners (648 summed floors minus the triple-owned row).
              # This is a transferred lower bound, not a new measured baseline.
              # The overlay and annotation PostgreSQL proofs skipif-gate on
              # their own variables, so they get the gate DSN under those too.
              db_env_aliases=("OVERLAY_PG_URL", "ANNOTATION_PG_URL")),
        # W4h S1 rows: eight store (rows 1-7 and 13), five router (rows 8-11 and 14), one static.
        # Execution counts are verified by the paired planner.
        Suite("platform-ios-ship-source-catalog", "platform iOS source catalog", "pytest",
              REPO_PARENT, _py_pytest(f"{repo_name}/platform/tests/test_ios_ship_source_catalog.py"),
              8, db_gated=True),
        Suite("server-ios-ship-source-routes", "server iOS source routes", "pytest",
              SERVER, _py_pytest("tests/test_ios_ship_source_routes.py"), 5),
        Suite("platform-ios-ship-source-catalog-static", "platform iOS source catalog static", "pytest",
              REPO_PARENT, _py_pytest(f"{repo_name}/platform/tests/test_ios_ship_source_catalog_static.py"), 1),
        Suite("platform-demo-session-deps", "platform demo identity and denied dependencies", "pytest",
              REPO_PARENT, _py_pytest(f"{repo_name}/platform/tests/test_demo_session_deps.py"),
              47, db_gated=True),
        # Dependency-free *_static proofs must run even with NO Postgres: the
        # conftest's pytest_ignore_collect exempts them, so this un-gated suite
        # keeps them in the gate on a clean checkout.
        # This list must name EVERY platform/tests/*_static.py except the source
        # catalog row with its dedicated owner above. The db_primitives
        # and db_readiness files were missing, and because the `platform` suite
        # above is db_gated they ran NOWHERE on a clean checkout -- 26 tests
        # outside the gate entirely, 24 of them dependency-free and 2 DB-gated
        # (both skips live in test_db_primitives_static.py). The schema proof is
        # also explicit here so this PR cannot ship its dependency-free
        # assertions ungated.
        # Explicit file targets, not the dir, so the COLLECTED count stays
        # invariant to DB presence. The floor below is the EXECUTED count on a
        # host with no DATABASE_URL. The A1 migration/readiness change executes
        # 164 of 166 collected tests. Registering annotation_store_static adds
        # 8 dependency-free tests, so this tree executes 172 of 174 collected;
        # the 2 DB-gated skips remain the ones named in allowed_skip_reasons.
        # 2026-08-04. History of the floor: 96 (2026-07-28, 98 collected);
        # #256 and #401 then added 6 tests that only surfaced as a drift
        # note (#432 moved the floor to 102 for those);
        # test_overlay_store_static.py (20 dependency-free tests, added with
        # the T1 overlay lane) was registered NOWHERE until this entry picked
        # it up. gate-runner-selftest now pins this list against
        # glob("platform/tests/*_static.py") so the next *_static.py file
        # cannot silently run nowhere.
        # Card PIPE-3 added 3 tests here (2 in test_db_readiness_static.py, 1
        # in test_db_schema_proof_static.py) proving their hand-pinned
        # closed-world registry checks -- the migration manifest tail, and
        # "every shipped table has a proven readiness contract" -- still go
        # RED and now name their own file:line plus a remediation instead of
        # a bare AssertionError. Executed count on this tree is now 175, but
        # the floor stays 172: scripts/test_gate_runner.py:68 pins this exact
        # number and is out of this card's file boundary, so 175 reports as a
        # PASS with an "(executed-count drift: expected >= 172, got 175)"
        # note rather than moving the floor unilaterally. Re-measure and move
        # both together in one PR that can touch test_gate_runner.py.
        # 2026-08-28, soft-delete guard card: RE-MEASURED and both floors
        # moved together (this card does touch test_gate_runner.py). 183
        # collected across the 11 *_static.py files, 181 executed on a
        # no-DB host, 2 DATABASE_URL-gated skips (both in
        # test_db_primitives_static.py). That closes the standing 172-vs-175
        # drift as well as adding this card's 6 tests.
        Suite("platform-static", "platform/tests *_static (no DB)", "pytest", REPO_PARENT,
              _py_pytest(f"{repo_name}/platform/tests/test_ledger_static.py")
              + [f"{repo_name}/platform/tests/test_hashing_static.py",
                 f"{repo_name}/platform/tests/test_replay_static.py",
                 f"{repo_name}/platform/tests/test_evidence_freeze_static.py",
                 f"{repo_name}/platform/tests/test_db_primitives_static.py",
                 f"{repo_name}/platform/tests/test_db_readiness_static.py",
                 f"{repo_name}/platform/tests/test_demo_inventory_contract_static.py",
                 f"{repo_name}/platform/tests/test_db_schema_proof_static.py",
                 f"{repo_name}/platform/tests/test_overlay_store_static.py",
                 f"{repo_name}/platform/tests/test_ios_ship_schema_static.py",
                 # Owned by platform-ios-ship-source-catalog-static; same
                 # conftest chain, no DB/alias reads (see B1 audit above).
                 f"{repo_name}/platform/tests/test_annotation_store_static.py",
                 # The soft-delete guard (migration 0050). Registered in the
                 # SAME change that adds the file, because
                 # test_every_platform_static_file_is_registered_in_platform_static
                 # pins this list against glob("*_static.py") -- an unregistered
                 # *_static.py runs nowhere, which is the exact vacuous-green
                 # this list exists to stop.
                 f"{repo_name}/platform/tests/test_soft_delete_guard_static.py",
                 f"{repo_name}/platform/tests/test_identity_display_name_static.py",
                 f"{repo_name}/platform/tests/test_binding_grant_static.py",
                 f"{repo_name}/platform/tests/test_binding_grant_issuance_static.py",
                 f"{repo_name}/platform/tests/test_org_self_provision_gate_static.py",  # SP2 invite-only org gate
                 f"{repo_name}/platform/tests/test_org_export_scope_static.py",  # P-153 export ownership scope
                 f"{repo_name}/platform/tests/test_campaign_plan_policy_static.py",
                 f"{repo_name}/platform/tests/test_web_page_template_static.py",
                 f"{repo_name}/platform/tests/test_drawing_import_contract_static.py",  # UI import source kind contract
                 ], 267,  # The source-catalog static row has its own owner.
              uses_database=True, database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",)),
        # The committed replay fixture is dependency-free and catches hash or
        # replay drift before a PR reaches the GitHub simulator-gate workflow.
        Suite("platform-org-acceptance", "platform organization acceptance", "pytest", REPO_PARENT,
              _py_pytest(f"{repo_name}/platform/tests/test_org_acceptance.py"), 11, db_gated=True),  # +1 demo observation
        Suite("platform-simgate-self-test", "platform simulator-gate self-test", "script",
              REPO_PARENT,
              [sys.executable, f"{repo_name}/platform/simgate/run.py", "--self-test"], None),
        # --- scripts (cwd=SCRIPTS_DIR) --- #
        # cwd=SCRIPTS_DIR, not REPO: `python -m pytest` puts the cwd on
        # sys.path, and the repo root would shadow the stdlib `platform`.
        # mq-review-codebuild: moved into this group 2026-09-06 (round 2,
        # IAM/loader fit); it always ran with cwd=SCRIPTS_DIR, it just wasn't
        # registered in this section yet. Floor 14 -> 18: the dedicated-role
        # dry-run pins, the 40-hex headRefOid guard, the stdin-not-argv token
        # pin, and mq.sh's accept path executed against a stub python3.
        Suite("mq-review-codebuild", "scripts test_mq_review_codebuild.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_mq_review_codebuild.py"), 40),
        Suite("scripts-native-release-producer", "scripts test_native_release_producer.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_native_release_producer.py"), 32),
        Suite("scripts-native-preview-worker", "scripts tests/test_native_preview_worker.py", "pytest",
              SCRIPTS_DIR, _py_pytest("tests/test_native_preview_worker.py"), 184),
        Suite("scripts-native-preview-service", "scripts tests/test_native_preview_service.py", "pytest",
              SCRIPTS_DIR, _py_pytest("tests/test_native_preview_service.py"), 48),
        Suite("scripts-native-preview-completion", "scripts tests/test_native_preview_completion.py", "pytest",
              SCRIPTS_DIR, _py_pytest("tests/test_native_preview_completion.py"), 56),
        Suite("scripts-native-session-contract", "scripts tests/test_native_preview_session_contract.py", "pytest", SCRIPTS_DIR,
              _py_pytest("tests/test_native_preview_session_contract.py"), 133),
        Suite("scripts-native-command-journal", "scripts tests/test_native_preview_command_journal.py", "pytest", SCRIPTS_DIR,
              _py_pytest("tests/test_native_preview_command_journal.py"), 46),
        Suite("scripts-native-command-coordinator", "scripts tests/test_native_preview_command_coordinator.py", "pytest", SCRIPTS_DIR,
              _py_pytest("tests/test_native_preview_command_coordinator.py"), 39),
        Suite("scripts-native-preview-session", "scripts tests/test_native_preview_session.py", "pytest",
              SCRIPTS_DIR, _py_pytest("tests/test_native_preview_session.py"), 61),
        Suite("scripts-native-preview-host", "scripts tests/test_native_preview_host.py", "pytest",
              SCRIPTS_DIR, _py_pytest("tests/test_native_preview_host.py"), 43),
        Suite("scripts-native-preview-store", "scripts tests/test_native_preview_store.py", "pytest",
                SCRIPTS_DIR, _py_pytest("tests/test_native_preview_store.py"), 157),
        Suite("scripts-native-preview-entry", "scripts tests/test_native_preview_entry.py", "pytest",
              SCRIPTS_DIR, _py_pytest("tests/test_native_preview_entry.py"), 18),
        # Proves labelled sizing replay isolation; opens loopback sockets and short-lived child Pythons only.
        Suite("scripts-proof-string-sizer", "scripts test_proof_string_sizer.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_proof_string_sizer.py"), 70),
        Suite("scripts-seed-proof-drawings", "scripts test_seed_proof_drawings.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_seed_proof_drawings.py"), 5),
        # 34 -> 47 measured 2026-10-13: PP-2d libpq environment isolation and real startup packets. A1/C1: 85 collected, +28 fake native rows and +7 C1 rows. A1d +2. A1e +2
        Suite("scripts-proof-project-pg", "scripts test_proof_project_pg.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_proof_project_pg.py"), 89),
        # Records A/A2/B/C/D/E/A1/C1/A1c/A1e and PP-3B: measured 32 boundary/runtime + 34 authority + 22 execution + 134 lifetime + 45 receipt + 5 C1 + 1 A1c + 2 A1e + 21 browser + 6 A1b rows + 3 source rows + 3 native selection rows + 3 run-root store rows + 1 heartbeat runtime row + 1 reservation rollback row + 4 teardown and receipt rows + 18 R14-F1 replay custody rows.
        Suite("scripts-proof-project", "scripts test_proof_project.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_proof_project.py"), 376),
        # R14-F1: 29 injected-effect replay custody rows.
        Suite("scripts-proof-project-sizing", "scripts test_proof_project_sizing.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_proof_project_sizing.py"), 62),
        Suite("scripts-solar-w1-studio-solve", "scripts test_solar_w1_studio_solve.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_solar_w1_studio_solve.py"), 12),
        # S11 unit sync (2026-09-22): the declaration-only builtin, its producer on a
        # synthetic two-panel intake, and the settings evidence family. Every case is
        # hermetic (no skipif, no network, the committed fixture only for its hash and
        # revision), so the floor is the exact count on every runner: 20 test
        # functions, 9 parametrized over literal lists (2+2+7+5+5+2+5+4+2 = 34) + 11.
        Suite("scripts-solar-w1-studio-unitsync", "scripts test_solar_w1_studio_unitsync.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_solar_w1_studio_unitsync.py"), 45),
        # Studio's panel-group producer on a synthetic two-group intake: 3 graph and
        # evidence checks + 8 refusals (5 parametrized). No skips, no host gating.
        Suite("scripts-solar-w1-studio-groups", "scripts test_solar_w1_studio_groups.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_solar_w1_studio_groups.py"), 11),
        # S16 (2026-09-22): the zone producer on a synthetic two-block intake, its
        # zone-aware grouping run, the overlapping-window partition and its
        # refusals, and the identity map carrying the zones and their members and
        # no other panel. Hermetic (the committed schema file only for its hash and
        # revision), so the floor is the exact count on every runner: 10 tests +
        # one parametrization over 7 literal zone specifications = 17.
        # 17 -> 21 on 2026-09-22 (S18): a window-less zone created empty, a windowed
        # zone selecting nothing still refused, groups-family metadata building
        # one-group-per-zone evidence, and that flag refused without --group.
        Suite("scripts-solar-w1-studio-zones", "scripts test_solar_w1_studio_zones.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_solar_w1_studio_zones.py"), 21),
        # S19 (2026-09-22): the group-delete producer on a synthetic eleven-group intake
        # (the count the captured plugin run printed), the same intake through the groups
        # producer to prove the delete started from the committed grouped state, and the
        # refusals, plus rule G8 from both sides (an emptied graph maps nothing, a grouped
        # one maps its groups and their members). Hermetic (the committed schema file only
        # for its hash and revision), so the floor is the exact count on every runner:
        # 8 tests + one parametrization over 5 literal parameter overrides = 13.
        Suite("scripts-solar-w1-studio-group-delete", "scripts test_solar_w1_studio_group_delete.py",
              "pytest", SCRIPTS_DIR, _py_pytest("test_solar_w1_studio_group_delete.py"), 13),
        # S20 (2026-09-22): the panel-remove producer on a synthetic eleven-group intake
        # (the group count the captured plugin run left behind), the same intake through
        # the groups producer to prove the removal started from the committed grouped
        # state, the rename rule G3 forces when a group's lowest handle leaves, and the
        # refusals. Hermetic (the committed schema file only for its hash and revision),
        # so the floor is the exact count on every runner: 8 tests + one parametrization
        # over 4 literal refusals + one over 5 literal parameter overrides = 17.
        Suite("scripts-solar-w1-studio-panel-remove", "scripts test_solar_w1_studio_panel_remove.py",
              "pytest", SCRIPTS_DIR, _py_pytest("test_solar_w1_studio_panel_remove.py"), 17),
        # S21 (2026-09-22): the string-delete producer on the committed rooftop capture.
        # The solve half is the solve producer, so the 66 circuits it deletes from are
        # the plugin's own, and that same capture is the baseline for what survived.
        # Covers the delete, the panels it leaves unwired, rule G8 (every panel mapped,
        # no deleted circuit), the strings evidence in both the partial and the
        # everything-deleted case, and the refusals. Hermetic (the committed rooftop
        # fixture, intake, placement, sizing and solve capture only; no network), so the
        # floor is the exact count on every runner: 9 tests + one parametrization over
        # 3 literal malformed ids = 12.
        Suite("scripts-solar-w1-studio-string-delete", "scripts test_solar_w1_studio_string_delete.py",
              "pytest", SCRIPTS_DIR, _py_pytest("test_solar_w1_studio_string_delete.py"), 12),
        # S23 (2026-09-22): the single-string-add producer on the committed rooftop
        # capture. The solve half is the solve producer and the delete half is the
        # string-delete producer, so the circuits it adds beside are the plugin's own 66
        # and the panels it wires are ones a real delete freed. Covers the named order
        # (the capability's output, never sorted), the three-panel circuit no solve on
        # this drawing can cut (its shortest is 12), the panels left over, rule G8 (the
        # added circuit mapped, the deleted ones gone), the strings evidence, and the
        # refusals. Hermetic (the committed rooftop fixture, intake, placement, sizing
        # and solve capture only; no network), so the floor is the exact count on every
        # runner: 9 tests + one parametrization over 3 literal malformed handles = 12.
        Suite("scripts-solar-w1-studio-string-add", "scripts test_solar_w1_studio_string_add.py",
              "pytest", SCRIPTS_DIR, _py_pytest("test_solar_w1_studio_string_add.py"), 12),
        # S24 (2026-09-22): the panel-add producer on the same synthetic eleven-group
        # intake the panel-remove producer uses. The grouping half is the groups producer
        # and the freeing half is the panel-remove builtin, so the claim starts from a
        # committed grouped state; the receiving group is an island 5000 in away, which
        # is a membership the kernel would never produce. Covers the claim, rule G3's
        # rename when the claimed handle is the lowest, rule G8 (every group and every
        # member mapped), the emptied slot a group reuses when it reclaims its own panel,
        # and the refusals. Hermetic (the committed schema file only for its hash and
        # revision), so the floor is the exact count on every runner: 9 tests + one
        # parametrization over 6 literal refusals + one over 5 literal parameter
        # overrides = 20.
        Suite("scripts-solar-w1-studio-panel-add", "scripts test_solar_w1_studio_panel_add.py",
              "pytest", SCRIPTS_DIR, _py_pytest("test_solar_w1_studio_panel_add.py"), 20),
        # S27 (2026-09-22): the auto-fill producer on the committed rooftop intake. The
        # grouping half is the groups producer and the removal half is the panel-remove
        # builtin, so the rebalance starts from a committed grouped state that the
        # captured 28 removals have made infeasible at a string length of 14. The same
        # producer with NO removals is the control it is diffed against, by SOURCE
        # HANDLE because entity ids are fresh per run. Covers the captured outcome
        # (exactly panel 8201, from the 71-panel group to the 137-panel one), the five
        # groups it leaves alone, the reopen, the two matrices the move touched, rule
        # G3's rename of the receiver, rule G8's mapping, the groups evidence, and the
        # refusals. S30 (2026-09-22) adds the --revert run: the same rebalance applied
        # and then undone, which puts the groups back to 71 and 137 with 8201 in the
        # 71-panel one and every other group untouched, where the plugin's own
        # AutoFillRevert leaves them at 70 and 138. Hermetic (the committed rooftop
        # fixture and intake only; no network), so the floor is the exact count on every
        # runner: 13 tests + one parametrization over 6 literal parameter overrides = 19.
        Suite("scripts-solar-w1-studio-autofill", "scripts test_solar_w1_studio_autofill.py",
              "pytest", SCRIPTS_DIR, _py_pytest("test_solar_w1_studio_autofill.py"), 19),
        # W5 (2026-09-24): AutoFillSolve, the auto-fill producer chained into the solve producer on the same
        # REMOVEPANEL fixture, replaying its committed stringer responses; the receiving group's regrid and
        # the grouped-only evidence scope. Hermetic (committed fixture, intake and responses), so the floor is
        # the exact count: 5.
        Suite("scripts-solar-w1-studio-autofill-solve", "scripts test_solar_w1_studio_autofill_solve.py",
              "pytest", SCRIPTS_DIR, _py_pytest("test_solar_w1_studio_autofill_solve.py"), 5),
        # S25 (2026-09-22): the MULTISTRING producer on the committed rooftop capture.
        # The solve half is the solve producer and the delete half is the string-delete
        # producer, so the circuits it re-strings beside are the plugin's own 66 and the
        # panels it feeds the stringer are ones a real delete freed. MULTISTRING is a
        # SOLVE over a sub-matrix, not the string-add builtin in a loop, so this covers
        # the sub-matrix (exactly the selected panels, every row and column occupied),
        # the Sequences the ported StringComboFunc computes, the cut the service returns
        # committed circuit for circuit in the solver's order, the record-then-replay
        # round trip, rule G8, and the refusals (unknown panel, already-wired panel,
        # malformed handle, repeated handle, and the two flag combinations that would
        # put a replayed run on the network). The sub-matrix answer is synthesized in
        # the test against the exact grid sent, so the suite is hermetic (the committed
        # rooftop fixture, intake, placement, sizing and solve capture only; no network)
        # and the floor is the exact count on every runner: 14 tests + one
        # parametrization over 3 literal malformed handles = 17.
        Suite("scripts-solar-w1-studio-string-multi-add",
              "scripts test_solar_w1_studio_string_multi_add.py", "pytest", SCRIPTS_DIR,
              _py_pytest("test_solar_w1_studio_string_multi_add.py"), 17),
        Suite("scripts-solar-parity-reachability", "scripts test_solar_parity_reachability.py",
              "pytest", SCRIPTS_DIR, _py_pytest("test_solar_parity_reachability.py"), 43),
        # Registered per the #29 fix-then-register rule (shipped without a
        # gate entry; measured 1 passed on this tree 2026-07-23).
        # 1 -> 2 on 2026-08-07: the staging relay's convergence contract
        # (a dispatched service is always accounted for, or the relay goes
        # red) is its own named test, so a scoreboard failure says which
        # invariant broke instead of pointing at the mega-test.
        # 2 -> 3 on 2026-08-07: the relay now orders its two services so the
        # one a superseded release abandoned goes first, and that one is
        # EXECUTED — the real dispatch script against a fake gh — so the named
        # test says which service the relay actually deploys first and onto
        # which tag, not merely whether its text still reads that way.
        Suite("build-platform-images-workflow",
              "scripts test_build_platform_images_workflow.py", "pytest",
              SCRIPTS_DIR,
              # 3 -> 4 (PR #519): test_staging_relay_reconciles_a_docs_only_build
              # executes the extracted manifest script against a fake gh and
              # asserts the tag a docs-only merge resolves, then feeds it to the
              # real dispatch script and asserts BOTH services deploy onto it.
              # 17 -> 19 on 2026-09-03: the relay now publishes the supply
              # evidence envelope it already dispatches, so a downstream lane
              # can reuse it (the provider refuses an envelope minted by any
              # other workflow). +1 that the published bytes come from the same
              # $evidence the dispatch output does and the publisher holds no
              # script or token, +1 that the envelope gets its OWN artifact,
              # because the finalizer reads the receipt with _zip_member and
              # that refuses any archive holding more than one file.
              # Queue-mode cutover: 37 base rows plus the PR retirement battery.
              _py_pytest("test_build_platform_images_workflow.py"), 53),
        # Vendored mushy-code integrity (PR #474 review, P2): the pin verifier
        # must be a CI fact, not a manual command. Registered with its suite the
        # day it shipped — no fix-then-register debt. 2 = verify READY + the
        # prove-the-checker-can-fail case.
        Suite("vendor-pin-verify", "scripts test_vendor_pin.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_vendor_pin.py"), 2),
        Suite("unit-economics-owner-report",
              "scripts test_render_unit_economics_issue.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_render_unit_economics_issue.py"), 3),
        # Auth0 Action drift check (P-088), registered WITH the file per the #29
        # fix-then-register rule. A read-only wrapper over deploy_auth0_actions.py
        # --check driven by a fake transport: no network, no DB, no skipif, no
        # parametrize, so 14 = its 14 test functions on every runner.
        Suite("auth0-action-drift-check", "scripts test_check_auth0_action_drift.py",
              "pytest", SCRIPTS_DIR, _py_pytest("test_check_auth0_action_drift.py"), 14),
        # SPA client drift (P-160): 12 fake-transport tests, no network.
        Suite("auth0-spa-client-drift-check", "scripts test_check_auth0_spa_client_drift.py",
              "pytest", SCRIPTS_DIR, _py_pytest("test_check_auth0_spa_client_drift.py"), 12),
        # Staging audience (P-178): 14 offline plan/apply tests, no network.
        Suite("auth0-staging-audience-check", "scripts test_auth0_staging_audience.py",
              "pytest", SCRIPTS_DIR, _py_pytest("test_auth0_staging_audience.py"), 14),
        Suite("scripts-investor-demo-link", "staging investor link provisioning and rotation",
              "pytest", SCRIPTS_DIR, _py_pytest("test_investor_demo_link.py"), 11 if os.name == "nt" else 10,
              allowed_skip_reasons=(r"Windows file ACLs require Windows",)),
        # 33 cases: 19 original functions (27 parametrized cases), plus three
        # dry-run plans, two digest round trips and the CI deploy contract. No network.
        Suite("auth0-action-deploy", "scripts test_deploy_auth0_actions.py",
              "pytest", SCRIPTS_DIR, _py_pytest("test_deploy_auth0_actions.py"), 33),
        # Actions cache bucket prune (2026-08-31). The bucket was at 92.7% of
        # its 10 GiB ceiling with 87% of the bytes in unreachable CodeQL
        # overlay-base databases, and the merge gate's 279 MB Playwright entry
        # was only surviving on read traffic. 35 = the whole decision surface
        # EXECUTED against the pure planner: the whitelist boundary (a real key
        # from the live bucket parses; the playwright and node-cache keys the
        # gate depends on do not, so they are never candidates), the
        # keep-newest-N-per-restore-key-group rule, four negative controls that
        # drive each fail-closed guard to refuse with a sabotaged plan plus a
        # positive control proving the refusals are attributable to the
        # sabotage, and the already-gone path (a 404 mid-run is idempotent
        # success, a 403 is not -- 2 of 153 deletes 404'd on the live
        # 2026-08-31 run, and failing on that would make this job red for
        # racing GitHub's own LRU). No network, no clock, no skipIf, so this
        # count is exact on every runner rather than a min across environments.
        Suite("prune-codeql-caches",
              "scripts test_prune_codeql_caches.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_prune_codeql_caches.py"), 35),
        # Prewarm staging relay (tf design W2). 20 = 13 EXECUTED cases (the
        # eligibility matrix run against the real step body with a fake gh,
        # plus the migration-surface refusal and its fail-closed preview case
        # run against real git repos) + 7 read assertions. The executed half
        # is the point: this relay stages UNMERGED code onto a task holding
        # the real staging role, so "an approval a later CHANGES_REQUESTED
        # overrode does not still buy a stage" has to be a run, not a grep.
        Suite("prewarm-staging-cutover-workflow",
              "scripts test_prewarm_staging_cutover_workflow.py", "pytest",
              SCRIPTS_DIR,
              # 20 -> 22: CI (jq 1.6) rejected `--arg label`, a jq KEYWORD, that
              # a jq 1.8 workstation accepts. Two static guards now scan for the
              # class -- a binding that shadows a jq keyword, and a field
              # suffixed onto an optional iterator -- rather than for that one
              # instance.
              # 22 -> 24: the trigger set is a secret-handling decision, so it
              # is pinned, and so is the rule that the merge preview is READ and
              # never executed while the cross-repo token is in scope.
              # 24 -> 25: STAGE_SERVICES is pinned. It read `web` alone while the
              # app deploy job was self-hosted (a run holds the staging mutex
              # while it waits for a runner); since that job moved to an
              # ephemeral CodeBuild runner it reads `web app`, and a change in
              # either direction must come back through that test.
              # 25 -> 26: the run-URL extraction is guarded (|| true) so a gh that prints no run URL falls back to the mark scan instead of aborting the loop before the next service.
              # (2026-09-05, later still) STAGE_SERVICES reads `web`: the app prewarm succeeds but its merge did not reuse it because main moved under the PR (stale stage); the pin names freshness as the way back.
              # 26 -> 39 (merge-queue slice B, relay group mode): the relay now
              # subscribes to merge_group (checks_requested) with a stage-group
              # job, the group twin of stage. Thirteen new rows: the trigger's
              # single type; the fixed mg-stage concurrency key that always
              # cancels in progress while a PR close still never does; the
              # group job's event_name-only if:; the eligibility step EXECUTED
              # to prove it reads no PR API and no label (queued is eligible by
              # construction); the exact-head checkout's ref/fetch-depth/
              # persist-credentials; the first-parent-equals-base check EXECUTED
              # against real git repos in both the matching and mismatched
              # cases (2 rows); the migration-surface refusal, the supply-set
              # step, and the dispatch step each pinned byte-identical to the
              # PR path's step body; the receipt's group object replacing pr;
              # the mg-<sha12> receipt artifact name; and the descale job's
              # explicit pull_request_target-only if: with the reaper comment.
              # The former both-service freshness pin now requires web only,
              # measured non-adoption, the plan-live-leg blocker and the way back.
              # 39 -> 43 (slice B v2): replace event-trust pins with live-queue
              # validation (queued and superseded rows), and pin the secret-free
              # dispatcher, main-ref guard, and recorded-base step guards.
              # Queue-mode cutover: 50 base rows plus the notice-only PR pin.
              # Native CodeBuild prewarm: five response cases each execute web
              # presence and app absence expectations, ten rows (69 -> 74).
              # 2026-09-09 app pause: 72 executed rows without unzip; three readiness rows still run in CI.
              # 72 to 74: group wait budget invariant and its smaller budget falsifying twin.
              # Still 74: the timeout failure path extends the existing falsifying twin.
              _py_pytest("test_prewarm_staging_cutover_workflow.py"), 75,
              allowed_skip_reasons=(r"no unzip in this bash \(CI always has one\)",)),
        # Merge-queue group controller (slice C: mq-review, mq-supply,
        # mq-prewarm). 84 cases cover the executed matrix and structural pins.
        # The executed matrix includes mq-review's GraphQL
        # pagination and post-check re-read run against a fake gh (a queue
        # entry that only exists on page 2 is exactly what a broken
        # pagination loop would miss), the four-case newest-status-wins
        # matrix over a two-member group (one member with no
        # kimi-critic-review status at all must fail the whole group, not
        # just itself), and the docs-noop recompute runs against a real git
        # repository reusing the same scripts/docs_noop_filter.py the build
        # workflow does. The rest are structural pins with no local
        # executable surface: the provider-check list mirrored from
        # build-platform-images.yml's adopt job, the receipt names and
        # per-service terraform checks (service, image_tag, weights_touched
        # false), the docs-only and migration-refusal exemptions, mq-prewarm's
        # if:always() plus its explicit dependency-failure branch, the
        # concurrency key, least permissions, and the OIDC role used to read
        # CodeBuild status and the rail's CloudWatch receipts.
        Suite("merge-queue-workflow",
              "scripts test_merge_queue_workflow.py", "pytest",
              # Native receipts: seven field refusals, five statuses, six log streams.
              # 2026-09-09 app pause keeps 96 executed rows: next-group receipt becomes web only.
              # 96 -> 106 on 2026-09-10 (mq-admission-gate v1): mq-review decides
              # pull_request admission itself instead of an unconditional
              # success. +4 kimi state cases, +1 newest-by-created_at proof,
              # +2 unreadable-gate refusals, +1 status/event-guard structural
              # pin, +1 no-open-PR no-op, +1 merge_group-path-unchanged pin.
              # Still 106 on 2026-09-10 (mq-admission-gate v2, critic RED on
              # v1's status trigger: a status-triggered run's GITHUB_SHA is
              # always the default branch tip, never the PR head): the status
              # trigger and its re-decision step are deleted, taking the
              # status/event-guard structural pin and the no-open-PR no-op
              # with them (-2), replaced by a no-status-trigger structural pin
              # covering mq-supply and mq-prewarm's restored conditions (+1)
              # and a same-second admission tie-break row (+1). Net unchanged.
              # 106 -> 107 on 2026-09-10 (mq-admission-gate r3, critic RED on
              # 58688301: the merge_group arm's tie-break didn't reverse
              # before sort_by while the pull_request arm did, so the two
              # picked opposite entries on a same-second tie): the
              # merge_group arm now reverses too, and a row pins both arms'
              # selection expressions byte-identical (+1).
              # 107 -> 123 on 2026-09-12 (mq-admission-rerun): rerun decisions and task #34 wait pin.
              # 123 -> 128 on 2026-09-12 (mq-admission-rerun r2): the POST waits for the run to complete, with read-failure and budget pins.
              SCRIPTS_DIR, _py_pytest("test_merge_queue_workflow.py"), 128),
        Suite("platform-release-manifest",
              "scripts test_platform_release_manifest.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_platform_release_manifest.py"), 88),
        # The staging convergence FINALIZER's own suite. It shipped with the
        # finalizer on 2026-08-13 and was never registered, so ~1100 lines of
        # provider-evidence tests never ran on any PR. It could not run the
        # ordinary way: the subject imports `scripts.platform_release_manifest`,
        # which needs the repo root importable, and the repo root carries a
        # `platform/` package that shadows the stdlib module pytest's own
        # plugins import at load time. The suite now widens sys.path from inside
        # the test file, after its stdlib preload, so it runs from SCRIPTS_DIR
        # like every other scripts suite. Registered per the #29
        # fix-then-register rule. 61 = the 54 that existed unregistered, minus
        # the 2 arrival-source tests whose contract this PR replaced, plus the 9
        # covering the recorded-drift arrival block (exact main reads no tree,
        # product drift is recorded not refused, non-surface drift stays clean,
        # an addition into a surface is caught by blob comparison, the
        # surface-parity opt-in still refuses, unusable tree evidence and an
        # absent declared input both fail closed, the broken-ancestry matrix,
        # and the end-to-end receipt carrying arrival_source). Measured on this
        # tree 2026-09-02: 61 passed, 117 subtests passed, 0 skipped. Every test
        # is an in-process fake-provider check with no DB, network or platform
        # gate, so the count is identical in every environment. Re-measured on
        # this tree 2026-09-02 after admitting the provider's deploy_mode into
        # the frozen requested-key set and closing it to {normal, prewarm}:
        # 63 passed, 132 subtests passed, 0 skipped. Re-measured on this tree
        # 2026-09-02 after putting isinstance first on every closed-vocabulary
        # membership test a provider value reaches, so an unhashable list or
        # dict fails closed with a reason code instead of raising a bare
        # TypeError: 66 passed, 222 subtests passed, 0 skipped.
        # 66 -> 68 on 2026-09-03: a prewarm receipt is admitted as well-formed
        # (that is #945's closed set) but refused at SELECTION, once it has
        # matched THIS supply, because a prewarm leg ends before the flip. Two
        # tests: a matching prewarm refused, and an UNRELATED prewarm in the
        # same window filtered rather than fatal - the second is the regression
        # test for refusing it at shape-validation time instead, which aborted
        # the finalizer on a receipt belonging to some other release.
        # 68 -> 71 on 2026-09-03: the auto-detected frontier. A later
        # release still deploying no longer aborts it (the explicit path was
        # already immune, its API window being bounded), activity inside its own
        # window still does, and an absent frontier is now a different reason
        # from an ambiguous one. Measured on the rebased tree, not derived:
        # 71 passed, 224 subtests passed, 0 skipped.
        Suite("platform-staging-convergence",
              "scripts test_platform_staging_convergence.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_platform_staging_convergence.py"), 83),
        Suite("production-web-release",
              "scripts test_production_web_release.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_production_web_release.py"), 17),
        # Registered with its suite the day it shipped, no fix-then-register
        # debt. The reconcile planner is pure evidence resolution driving a fake
        # provider, with no DB, network or platform gate, so the count is
        # identical in every environment. Measured on this tree 2026-09-03:
        # 14 passed, 17 subtests passed, 0 skipped.
        Suite("reconcile-staging-fleet",
              "scripts test_reconcile_staging_fleet.py", "pytest",
              # 14 -> 22 on 2026-09-03 with arming: the plan now resolves the
              # relay's published envelope and says whether it may be
              # dispatched, and the lane's own shape is pinned here (it ships
              # DORMANT, exactly one step can mutate, and that step is gated on
              # the arm decision). +1 regression that every step carries the
              # release's real per-service immutable_lookup_tag: the tag used to
              # come from a CLI flag the workflow never passed, so every
              # constructed dispatch read `image_tag=`, and the provider deploys
              # whatever tag it is handed.
              # 22 -> 23 on 2026-09-03: BOTH relay envelopes gate armability.
              # The three v3 dispatch inputs travel together, so a lane holding
              # only the supply envelope is refused at the provider's
              # digest-aware consumer-contract gate before any credential.
              SCRIPTS_DIR, _py_pytest("test_reconcile_staging_fleet.py"), 23),
        Suite("production-tenant-header-probe",
              "scripts test_production_tenant_header_probe.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_production_tenant_header_probe.py"), 18),
        # These entrypoint checks shipped with the instant-execution container
        # contract but were never registered in the aggregate gate. The mode
        # checks are hermetic file reads, so their measured counts are exact.
        Suite("instant-app-entrypoint",
              "scripts test_instant_app_entrypoint.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_instant_app_entrypoint.py"), 2),
        Suite("instant-harness-entrypoint",
              "scripts test_instant_harness_entrypoint.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_instant_harness_entrypoint.py"), 2),
        # This is a main() assert script, not a pytest collection target.
        Suite("instant-execution-container-contract",
              "scripts test_instant_execution_container_contract.py", "script",
              SCRIPTS_DIR,
              [sys.executable, "test_instant_execution_container_contract.py"], None),
        # --- the gate runner's own spawn-failure/retry behavior (this file) --- #
        # Floor 57: the 29 measured 2026-07-28, plus the 18 sharding tests
        # (partition determinism, catalog fingerprint incl. toolchain-path
        # canonicalization, the glob pin on platform/tests/*_static.py, shard
        # CLI rejections, and the fan-in verifier's accept cases + refusal of
        # every corruption class incl. below-floor PASS and ungated SKIP),
        # measured on this tree 2026-08-04; plus the 10 tree-bound gate-proof
        # tests (emission refusal on dirty/non-git checkouts, verification of
        # every forgery class, proof CLI rejections, the emit-only-on-PROVEN
        # wiring, and the test-gate.yml reuse-shape pin), measured 2026-08-05;
        # plus the executor-suite registration pin (floor mirror, cwd/-P
        # shape, opt-in Postgres allowlist, and the two collision-breaking
        # package anchors), measured 2026-08-05; plus the no-apt pin on the
        # workflow's chromium step (the shard-makespan fix, 2026-08-05).
        # Every test here is a pure in-process file/behaviour check with no DB,
        # network or platform gate, so this floor IS the count in every
        # environment, not a lowest-common-denominator across them.
        Suite("gate-runner-selftest", "scripts test_gate_runner.py", "pytest",
              # 59 -> 60 on 2026-08-17: the catalog fingerprint now normalizes
              # each cwd against REPO, so a runner that hands every job its own
              # checkout root is its own named test.
              # 60 -> 66 on 2026-09-02: three PRs added tests here and none
              # moved the floor, so the runner that exists to catch exactly
              # this drift was carrying six tests of its own untracked.
              # Recovered per-commit rather than absorbed as a lump, because
              # this file's convention is to record WHY a floor moved:
              #   #732 (3d96352f) +3  the two "real refusal is the primary
              #                       note" cases, pytest and vitest, plus the
              #                       scoreboard rendering the floor column as
              #                       a minimum and not an equality
              #   #769 (29051a82) +2  the .js-family vitest skip being
              #                       nameable/allowlistable, and a .jsx skip
              #                       that is NOT allowlisted still failing
              #   #820 (bc7cb183) +1  the operator suites pinned to their
              #                       measured floors
              # The header above still holds: no DB, network or platform gate
              # anywhere in this file, so 66 is the count in every environment
              # rather than a lowest-common-denominator across them, and that
              # is measured on both sides rather than asserted. CI
              # gate-shard-0 of runs 33663393817 (PR #929, whose merge tree is
              # main at 237b90c0) and 33662970009 (an independent branch) each
              # printed `scripts test_gate_runner.py  >=60  66  PASS` with no
              # skip note; a local run on 237b90c0 agrees at 66 executed, 0
              # skipped.
              # 66 -> 73 (fix/gate-audit-registry-outage, round 1, 2026-09-04):
              # +7 for the harness-audit-high registry-outage fix -- clean/
              # real-advisory/recovers-after-two-outages/still-UNAVAILABLE-
              # after-three cases, the named worst-case-wall constant, the
              # scoreboard's NOT PROVEN BY AUDIT line, and the shard fan-in
              # treating UNAVAILABLE as not-FAILED.
              # 73 -> 82 (same branch, round-1 REVIEW FIX, 2026-09-04): +9 for
              # the three round-1 blockers plus the nits, none of which moved
              # this floor when they landed:
              #   blocker 1 (fail-open classifier) +3: the exact EJSONPARSE/
              #     package-version false-positive repro, the four real
              #     line-adjacent transport signals, the severity-aware FAIL
              #     count (folds in nit 5)
              #   blocker 2 (UNAVAILABLE became a reusable green proof) +5:
              #     emit_gate_proof's audit_suites + lockfile_blob_sha,
              #     verify_gate_proof refusing an UNAVAILABLE audit suite, the
              #     fan-in refusing a non-npm-audit UNAVAILABLE as corruption,
              #     failing closed with no prior proof, and proving via
              #     lockfile-blob transitivity against a matching one
              #   blocker 3 (vacuous scoreboard-line test) +1: asserting the
              #     "NOT PROVEN BY AUDIT:" prefix starts its OWN printed line
              #     exactly once per row, which a real mutation (deleting the
              #     callout block) now turns red
              #   nit 4 (NOTE column ballooning the whole table) +0 test but
              #     the truncation is pinned by the blocker-3 rewrite's sibling
              #     assertion; _lockfile_blob_sha's own direct pin: +1
              # 82 -> 85 (same branch, round-2 REVIEW FIX, 2026-09-04): +3
              # for the round-2 blocker, which was that the SHIPPED CI
              # wiring ranked prior proofs backwards. test-gate.yml lists
              # candidates newest-created FIRST and copies them in that
              # order, so every file mtime is its copy time and mtime order
              # is exactly reversed; ranking now reads the artifact id out
              # of the <artifact_id>.json name the workflow writes.
              #   +1 the newest ARTIFACT ID wins over the newest mtime,
              #     written in the order the workflow copies them so the
              #     old ranking would pick the oldest candidate
              #   +1 a filename that carries no artifact id is SKIPPED, not
              #     guessed newest
              #   +1 a proof without a PASS for EVERY registered audit suite
              #     is never verified (absent, UNAVAILABLE and MISSING all
              #     refuse), which is the other half of the same blocker
              # Local run on this tree (worktree C:/tmp/leaf-gate-audit):
              # 85 passed, 0 failed, in 25.58s. Wall time is NOT a contract:
              # three earlier runs of this same suite on this host measured
              # 94s, 140s and 356s, entirely tracking how many other lanes
              # were building at the time. The count is the contract; the
              # clock is not.
              # 2026-09-09 app pause verification reported 87 executed self-test rows, formerly 85.
              # +6 (2026-10-01, ephemeral PostgreSQL lane): the gate-DSN, required-database
              # and database-catalog tests, none environment-gated.
              SCRIPTS_DIR, _py_pytest("test_gate_runner.py") +
              # sip-r3b-1 adds the canonical Solar tool registration row.
              # sip-r3b-2 adds the deterministic creation registration row.
              # +1 (2026-10-10): canonical Solar admission policy registration.
              # 2026-10-10: sip-r6 adds one registration row (99 -> 100).
              # 2026-10-11: sip-r3c adds one registration row (100 -> 101).
              # 2026-10-11: sip-r3d adds one registration row (101 -> 102).
              # 2026-10-13: sip-r3e-1 adds one registration row (232 -> 233).
              # 2026-10-13: PP-1 adds one registration row (233 -> 234).
              # 2026-10-13: PP-2 adds one registration row (234 -> 235); R3e-2 one more (235 -> 236).
              # 2026-10-13: R14-E adds one registration row; measured 237 passing.
              # 2026-10-14: PP-3 record A adds one registration row (237 -> 238).
              # 2026-10-19: su-a4a adds one production proof registration row (238 -> 239).
              # W1C-3 adds the commit suite registration contract.
              # SEL-303b adds the mirror/stage-policy registration contract.
              # PP-3A2 F: 25 dispatch rows; measured 266 + 6 = 272.
              ["test_studio_walk_regression_gate.py", "ci/tests/test_selected_shards.py",
               "test_selected_gate_shards.py", "../tests/test_ci_selected_shards.py",
               "ci/tests/test_web_family.py", "ci/tests/test_web_family_integration.py"], 272),
        # Dormant process-capture core: pure Python fixtures, no strace or network.
        Suite("ci-process-capture-core", "scripts ci process capture core", "pytest",
              SCRIPTS_DIR, _py_pytest("ci/tests/test_process_capture_core.py"), 14),
        # Fast (<1s) static PR-diff test-hygiene gate (Wave 10B) and its unit tests.
        Suite("test-hygiene-check", "scripts ci test hygiene diff gate", "script",
              SCRIPTS_DIR, [sys.executable, "ci/test_hygiene_check.py"], None),
        Suite("scripts-ci-test-hygiene", "scripts ci test hygiene unit tests", "pytest",
              SCRIPTS_DIR, _py_pytest("ci/tests/test_hygiene_check.py"), 15),
        # Vendored from claude-config 30853fa12 (read_audit.py and suite_reads.py).
        # SHA256 read_audit.py: 72e422f5575bd0ed0f6714e488e9bef76c0e452a9a72d9f0d78c7be697dd6e8d
        # SHA256 suite_reads.py: c9493ac103e5b092eb736da7ab76c3d85612776f5c66b3594d438bd2696d9fff
        Suite("scripts-ci-read-audit", "scripts ci read audit", "pytest",
              SCRIPTS_DIR, _py_pytest("ci/tests/test_read_audit.py"), 358,
              requires_linux=True,
              allowed_skip_reasons=(r"pytest-xdist is not installed in leaf-web-demo CI",)),
        Suite("scripts-ci-suite-reads", "scripts ci suite reads", "pytest",
              SCRIPTS_DIR, _py_pytest("ci/tests/test_suite_reads.py"), 438),
        # The selector's own tests, so a selector or map change runs them in device CI.
        # cwd is the repo root; -P keeps the repo's platform/ package off sys.path.
        Suite("scripts-ci-selection", "scripts ci selection", "pytest",
              REPO, [sys.executable, "-P", "-m", "pytest", "-o", "pythonpath=scripts/ci",
                     "scripts/ci/tests/test_selection.py", "-q",
                     "--color=no", "-r", "s", "-p", "no:cacheprovider"], None),
        Suite("scripts-ci-run-all-gates-selection", "scripts ci run-all-gates selection", "pytest",
              REPO, [sys.executable, "-P", "-m", "pytest", "tests/test_run_all_gates_selection.py", "-q",
                     "--color=no", "-r", "s", "-p", "no:cacheprovider"], None),
        # cwd is the repo root; -P keeps it off sys.path so the repo's platform/
        # package cannot shadow the stdlib (the same reason as the executor suite).
        Suite("ci-process-capture-runner", "process capture runner", "pytest",
              REPO, [sys.executable, "-P", "-m", "pytest", "tests/test_process_capture_runner.py", "-q",
                     "--color=no", "-r", "s", "-p", "no:cacheprovider"], None),
        # Capture packaging (slice P3): the multiple-certificate manifest runs everywhere; the
        # strace smoke tests run only where strace exists (dedicated capture builds install it).
        Suite("ci-full-run-manifest-certificates", "process capture manifest certificates", "pytest",
              REPO, [sys.executable, "-P", "-m", "pytest", "tests/test_full_run_manifest_certificates.py", "-q",
                     "--color=no", "-r", "s", "-p", "no:cacheprovider"], None),
        Suite("ci-trace-smoke-linux", "process capture strace smoke", "pytest",
              REPO, [sys.executable, "-P", "-m", "pytest", "tests/test_trace_smoke_linux.py", "-q",
                     "--color=no", "-r", "s", "-p", "no:cacheprovider"], None,
              allowed_skip_reasons=(r"strace or Linux unavailable",)),
        Suite("public-host-contract", "scripts public host contract probe", "pytest",
              SCRIPTS_DIR, _py_pytest("test_public_host_probe.py"), 11),
        # W14 expand-contract migration gate: the pytest suite validates the
        # checker AND runs it over the real platform/migrations corpus, so a
        # contract-phase migration without its expand marker fails this gate
        # on every PR (test-gate.yml runs this runner).
        Suite("migration-expand-contract",
              "scripts test_migration_expand_contract_gate.py", "pytest",
              SCRIPTS_DIR, _py_pytest("test_migration_expand_contract_gate.py"), 12),
        # --- harness (cwd=harness) --- #
        Suite("harness-vitest", "harness npm test (vitest)", "vitest", HARNESS,
              [_npm(), "test", "--", "--exclude", "test/projectPhotoAssignmentCaller.test.ts"], 317,
              allowed_vitest_skips=(
                  # Actual producer: project-lifecycle-postgres.yml,
                  # Run canonical project source PostgreSQL tests. These
                  # hermetic exemptions require that PostgreSQL job to pass.
                  ("test/projectRepositorySourceInitialize.test.ts", 5),
                  ("test/projectRepositorySourceExport.test.ts", 4),
                  ("test/tenantRepoLease.test.ts", 4),
                  ("test/harnessSchema.pg.test.ts", 1),
                  ("test/pgSessionStore.contract.test.ts", 6),
                  # B-C6 conversation e2e: Postgres-gated (needs a live
                  # DATABASE_URL / PG_SESSION_STORE_TEST_URL), one test.
                  ("test/conversation.test.ts", 1),
                  # SBT-A compile gate: four real-binary parity cases need a
                  # built Branch checker (LEAF_BRANCH_COMPILE_BIN/REFS). The
                  # harness image build runs the same four packages against the
                  # Windows goldens and fails on any mismatch.
                  ("test/branchCompileCheck.test.ts", 4),
                  # The area-marks real-compiler case needs a built Branch checker
                  # (LEAF_BRANCH_COMPILE_BIN/REFS), like the four parity cases above.
                  ("test/branchTarget.test.ts", 1),
              )),
        Suite("harness-project-photo-assignment-caller", "harness trusted photo assignment caller", "vitest", HARNESS,
              [_npm(), "test", "--", "test/projectPhotoAssignmentCaller.test.ts"], 104),
        # --- web unit (cwd=web) --- #
        # The web workspace had NO unit runner until the T1 overlay card; its
        # only specs were Playwright e2e, which this gate runs separately. A
        # review found the 14 card tests executing nowhere in CI, so the
        # operator-facing decision surface -- both controls, untrusted text,
        # style sinks -- was unverified on every PR.
        # 35 -> 72: a FULL re-baseline, not an interim bump. The old floor sat
        # far below the real count, which is precisely the hazard the header
        # above describes: the suite could have lost every test of this
        # feature and still reported green. No environment divergence is
        # possible here -- all 72 cases are literal and unconditional, with no
        # skips, no parametrize, and no platform branch, and a collection or
        # import failure makes vitest FAIL rather than report a lower count,
        # so the CI-vs-local gap that pins the pytest floors does not apply.
        # 72 -> 76: cross-path de-duplication (one React crash is one row, and
        # the guard is proven able to decline) plus the boundary's uncapped
        # contract.
        # 76 -> 80: de-duplication that survives a flush. The reviewer's
        # counterexample (19 queued events, then one crash split across the
        # batch boundary) plus the three the hold has to keep true -- a held
        # row still sends when no boundary comes, a late boundary still
        # retracts, and pagehide carries a held row off a dying tab.
        # 80 -> 74: DESCOPED (PR #537). Four review rounds of cross-emitter
        # de-duplication are gone -- the load-bearing assumption (window.onerror
        # and componentDidCatch see the SAME Error object instance) does not
        # hold: a probe against the real ErrorBoundary showed DEV React calling
        # the throwing render function more than once, so the two emitters
        # routinely see two DIFFERENT instances, and the WeakMap-keyed design's
        # signature+time-bucket fallback silently merged distinct same-signature
        # crashes -- data loss, not a fix. The client no longer tries: the
        # global handler and the boundary each emit independently and the specs
        # that pinned the removed machinery (exactly-one-row across three
        # flush/pagehide orderings, dedup_key sharing, same-signature
        # suppression) are gone with it. Measured on this tree 2026-08-08.
        # 74 -> 86: bulk repo-wide floor sweep (89e0de06, "test(gates): absorb
        # measured residual floors", 2026-08-14). That commit folded 38
        # drifted floors into one mechanical pass with no per-suite rationale
        # recorded; this step's provenance beyond the commit itself is
        # unrecovered.
        # 86 -> 180: the floor was never re-measured through two more
        # test-adding PRs (#661 operator console, and the annotation decision
        # projection feature) that took the real count to 160, then PR #670
        # (squash 09112cdd, the post-callback token race fix) added 20 more
        # cases -- 7 in the new authBoot.test.js, 13 in the new
        # createSessionController.test.js -- and its own commit message
        # states "Web unit suite 180/180". Measured on THAT tree 2026-08-17:
        # 24 files, 180 tests, `npm run test:unit` in web/.
        # 180 -> 672: sixteen days of unmeasured drift, found while landing
        # PR #865. 180 held while the tree grew from 24 to 77 test files, so
        # ~490 executed cases -- 73% of the suite -- could have vanished and
        # this gate would still have printed PASS behind an "(executed-count
        # drift: expected 180)" note. The entries above call this the easy
        # case with "no skips anywhere"; that is no longer true, two
        # machine-gated files now skip (see allowed_vitest_skips below). Every
        # OTHER case is still literal and unconditional, no parametrize, no
        # platform branch, and a collection/import failure makes vitest FAIL
        # rather than report a lower count. At the 6ab65b5f snapshot, 672 was
        # the exact executed count without the local wasm artifact. A machine
        # that opted in with CAD_ENGINE_REAL_WASM=1 executed 685 there.
        # Evidence, 2026-09-02, all from gate-shard-2, which is where the
        # packer puts this suite. Five CI runs track the growth monotonically
        # across five merges, and the two trees measured locally match their
        # CI counterparts exactly, so this number is CI's and not this box's:
        #   run 33645303496  #912 merge tree                645 executed
        #   run 33646288071  #911 merge tree                659
        #   run 33649092752  #913 merge tree                660
        #   run 33650443868  #915 merge tree                660
        #   run 33651020047  #914 merge tree == main 6ab65b5f  672
        # #913 and #915 are independent runs of the SAME web tree (#915
        # touched no file under web/src), and both printed
        # `web npm run test:unit (vitest)  >=180  660  PASS  13 skipped`; the
        # local run there agreed exactly at 673 collected / 13 skipped / 660
        # executed. After the right-palette tests landed and the retired
        # single-purpose client-shell tests left, the floor advances again:
        # the integrated tree was 698 collected / 13 skipped / 685 executed.
        # W4d Slice B plus the lossless-handle correction measured 748
        # collected / 17 skipped / 731 executed without the local wasm build,
        # which is the number `expected` below still carries.
        #
        # That comment then went stale while the floor stayed correct: the
        # floor is a MINIMUM (coverage_verdict rule 2), so a growing suite
        # passes with an "(executed-count drift: expected 731)" note and
        # nothing ever forced the prose to keep up. Re-measured on the
        # standardization slice-2 tree (2026-09-03, Windows, no local wasm
        # build): 883 collected / 17 skipped / 866 executed, 90 files passed
        # and 1 skipped. The immediately preceding tree (origin/main
        # 1a49766) measured 820 collected / 17 skipped / 803 executed, so
        # slice 2's +63 is entirely its own new tests.
        #
        # `expected` is deliberately NOT raised here. Raising a floor is a
        # separate decision from correcting a description of the tree, and
        # doing both in a refactor PR would hide one behind the other.
        #
        # The 18 skips are exactly the three allow-listed files below: one
        # real-wasm harness case, sixteen editing-surface cases and the W4g-6
        # batch-atomicity case. An opted-in machine (local wasm build present)
        # executes them instead.
        # PR 2131 probes 2144 to 2147 (2026-10-22) measured worker RPC stalls
        # from oversubscription: four gate jobs share eight CPUs. Cap workers.
        # The historical 752-test floor above covered the whole suite. Vitest
        # shards files, not test counts; require nonempty execution until CI
        # supplies measured per-shard floors (752 / 3 is not a safe floor).
        # Includes src/solar/solarProjectMaterializationClient.test.js through
        # the normal src/**/*.test.{js,jsx} discovery, including initial publication.
        # These existing source-only contracts need installed Vitest dependencies,
        # not browser or build output. Run them once in the cheap phase.
        Suite("web-stage-source-contracts", "web stage and surface source contracts", "vitest", WEB,
              [_npm(), "run", "test:unit", "--", "src/site/surfaceGates.test.js",
               "src/site/toolCastStageBar.test.js", "--maxWorkers=1"], 1),
        *(Suite(f"web-vitest-{shard}", f"web npm run test:unit (vitest {shard}/{_WEB_VITEST_SHARDS})", "vitest", WEB,
              [_npm(), "run", "test:unit", "--", f"--shard={shard}/{_WEB_VITEST_SHARDS}",
               "--exclude=src/site/surfaceGates.test.js",
               "--exclude=src/site/toolCastStageBar.test.js", "--maxWorkers=2"], 1,
              allowed_vitest_skips=(
                  # Day-3 CAD engine real-build round trip: needs a compiled
                  # wasm artifact, which needs a Rust toolchain, so it exists
                  # only on a machine that ran the build and never on a runner.
                  # Opt in with CAD_ENGINE_REAL_WASM=1. One test.
                  ("src/cad/engineWasmHarness.realwasm.test.js", 1),
                  # Card F-3: the editing-surface acceptance cases drive the
                  # REAL compiled engine through a persistent-child double,
                  # gated on the same machine-local wasm artifact (never on a
                  # runner). Sixteen tests: twelve editing and persistence
                  # cases, the three W4d Draw-group cases, and the lossless
                  # u64-handle collision regression.
                  ("src/cadedit/cadEditSurface.test.jsx", 16),
                  # The optional real-engine batch suite has 12 baseline cases.
                  # BSP2 adds the layer/save/reopen/undo case, verified on the
                  # compiled engine. Keep both exact counts while older PRs finish.
                  ("src/cad/engineBatchAtomic.test.js", 12),
                  ("src/cad/engineBatchAtomic.test.js", 13),
                  # S01 lifecycle replay: four cases require the same optional
                  # compiled Node WASM package; executed proof retained separately.
                  ("src/cad/solarLifecycleReplay.test.jsx", 4),
              )) for shard in range(1, _WEB_VITEST_SHARDS + 1)),
        Suite("harness-tsc-noemit", "harness npx tsc --noEmit", "tsc", HARNESS,
              [_npx(), "tsc", "--noEmit"], None),
        Suite("harness-tsc-build", "harness npx tsc -p tsconfig.build.json", "tsc", HARNESS,
              [_npx(), "tsc", "-p", "tsconfig.build.json"], None),
        # kind="npm-audit" (not "script"): the advisory-bulk registry endpoint
        # has real outages, and a plain FAIL cannot tell "the lockfile has a
        # real advisory" apart from "npmjs.org answered 503 this minute". See
        # run_npm_audit_suite / _classify_npm_audit for the classification and
        # bounded-backoff contract (worst case AUDIT_WORST_CASE_WALL_S = 140s).
        # --fetch-retries=0 + --fetch-timeout bound ONE npm attempt so this
        # runner's own backoff is what retries, not npm's (default
        # fetch-timeout=300000ms x fetch-retries=2 measured the ~700-840s
        # shard this fix exists to close). --json gives a parseable advisory
        # report so a real finding is never confused with a transport error.
        Suite("harness-audit-high", "harness npm audit (high threshold)",
              "npm-audit", HARNESS,
              [_npm(), "audit", "--audit-level=high", "--json", "--no-fund",
               "--fetch-retries=0", f"--fetch-timeout={AUDIT_FETCH_TIMEOUT_S * 1000}"],
              None),
        Suite("web-customization-check", "web customization static check", "script", WEB,
              [_npm(), "run", "check:customization"], None),
        Suite("web-customize-panel-check", "R7 self-edit panel boundary check", "script", WEB,
              [_npm(), "run", "check:customize-panel"], None),
        Suite("web-staging-fixes-check", "web staging fix regression checks", "script", WEB,
              [_npm(), "run", "check:staging-fixes"], None),
        # Named separately as well as inside check:staging-fixes, so a failure
        # reports as the checkout lock rather than as a generic staging-fix chain.
        Suite("web-checkout-identity-check", "web single-writer checkout lock identity", "script", WEB,
              [_npm(), "run", "check:checkout-identity"], None),
        Suite("web-deployed-acceptance-contract",
              "web deployed authored CAD acceptance contract", "script", WEB,
              [_npm(), "run", "check:deployed-acceptance-contract"], None),
        Suite("web-prod-readonly-contract", "web production read-only proof contract", "script", WEB,
              [_npm(), "run", "check:prod-readonly-contract"], None),
        # These four scripts/test_*.mjs files had no automated consumer at all
        # (no npm script, no workflow) -- hand-run-only. That gap is why a real
        # defect (waitForInteractiveLogin resolving on the pre-navigation URL,
        # racing the operator's Universal Login typing) reached two live D1a
        # staging runs on 2026-08-17 before anyone caught it. All four are pure
        # fakes (mocked playwright/fetch, no network or browser launch), same
        # shape as web-deployed-acceptance-contract above.
        Suite("web-deployed-surface-synthetic-acceptance",
              "web deployed surface synthetic acceptance contract", "script", WEB,
              [_npm(), "run", "check:deployed-surface-synthetic-acceptance"], None),
        Suite("web-deployed-auth0-spa-origin-acceptance",
              "web D1a SPA-origin collector acceptance contract", "script", WEB,
              [_npm(), "run", "check:deployed-auth0-spa-origin-acceptance"], None),
        Suite("web-deployed-auth0-production-spa-origin-acceptance",
              "web D1a production SPA-origin collector acceptance contract", "script", WEB,
              [_npm(), "run", "check:deployed-auth0-production-spa-origin-acceptance"], None),
        Suite("web-collect-staging-auth0-principal-b",
              "web staging Auth0 synthetic principal B collector contract", "script", WEB,
              [_npm(), "run", "check:collect-staging-auth0-principal-b"], None),
        Suite("web-proof-receipt-contract",
              "web proof receipt contract", "script", WEB,
              [_npm(), "run", "check:proof-receipt"], None),
        # The proof's adapter contract had no automated consumer.
        Suite("web-author-quota-live-proof", "web author quota live proof contract", "script", WEB, [_npm(), "run", "check:author-quota-live-proof"], None),
        # The seeded workbench id is the deployed acceptance driver's contract
        # with the surface: it seeds a server-canonical id and requires that
        # exact drawing to open.
        Suite("web-workbench-id-contract",
              "web live workbench drawing id rule", "script", WEB,
              [_npm(), "run", "check:workbench-id"], None),
        # web/src/**/*.test.mjs is invisible to vitest (its include is
        # src/**/*.test.{js,jsx}) and each file needs its own npm script to
        # run at all, so these nine node:test files passed by hand and gated
        # nothing. Found landing #880, whose App.jsx pins had to go in a
        # .test.js file to be seen. error-classify.test.mjs came last: its
        # ConversePanel pin grepped for an `if` branch the panel had already
        # replaced with a copy map, so the pin had to be repaired before it
        # could gate anything.
        Suite("web-app-wiring", "App.jsx structural wiring pins", "script", WEB,
              [_npm(), "run", "check:app-wiring"], None),
        # PP-3B: explicit discovery; the script itself requires all 21 rows to pass.
        Suite("web-project-proof-contract", "web managed project proof contract", "script", WEB,
              ["node", "--input-type=module", "-e",
               "import { startVitest } from 'vitest/node'; const ctx = await startVitest('test', ['e2e/project/projectProof.test.mjs'], { config: false, run: true, environment: 'node', include: ['e2e/project/projectProof.test.mjs'], exclude: ['node_modules/**'], reporters: ['verbose'] }); if (!ctx) process.exitCode = 1; else { const rows = ctx.state.getFiles().flatMap(file => file.tasks); if (rows.length !== 28 || rows.some(row => row.type !== 'test' || row.result?.state !== 'pass')) process.exitCode = 1; await ctx.close(); }"], None),
        Suite("web-walk-unit", "Studio walk unit tests", "script", WEB,
              [_npm(), "run", "check:walk-unit"], None),
        Suite("web-elk-rank", "web node --test scripts/elk_rank.test.mjs", "script", WEB,
              ["node", "--test", "scripts/elk_rank.test.mjs"], None),
        Suite("web-ci-prebuilt-contract", "web node --test scripts/ci-prebuilt.test.mjs", "script", WEB,
              ["node", "--test", "scripts/ci-prebuilt.test.mjs"], None),
        # Proof-bundle content key and the persistent LEAF_CI_CACHE_DIR cache:
        # reads web/ and vendor/ to hash them, writes only under os.tmpdir(). It holds
        # web-tree (see _SERIAL_SUITE_REASONS) so a concurrent build cannot race the hash.
        Suite("web-proof-preview-contract",
              "web node --test scripts/proof-preview.test.mjs scripts/proof-bundle-cache.test.mjs", "script", WEB,
              ["node", "--test", "scripts/proof-preview.test.mjs", "scripts/proof-bundle-cache.test.mjs"], None),
        # Standardization slice 13d. ribbonClusters.js has carried an HONESTY
        # CONTRACT in its file header since W4d ("a greyed control with no
        # reason is the gap ToolsPanel's lock-note closed"), and nothing
        # enforced it: a reason map missing a key renders an EMPTY reason, and
        # `undefined` is silent — no test, no build error, no console warning.
        Suite("web-honesty-ladder",
              "every disabled or absent control carries a reason", "script", WEB,
              [_npm(), "run", "check:honesty-ladder"], None),
        # Standardization slice 4b. The guided tours spotlight by data-tour
        # anchor first (className chain as the fallback) and the step ->
        # anchor map lives in the Surface Contract, so an anchor a refactor
        # drops from a shell would fail SILENTLY at runtime: the fallback
        # keeps the tour working and nobody learns the anchor is dead. This
        # gate reads the contract and both shells' source and fails on that.
        Suite("web-tour-anchors",
              "every tour anchor the contract names exists in its shell's source", "script", WEB,
              [_npm(), "run", "check:tour-anchors"], None),
        Suite("web-composer-contract",
              "web composer prompt history + queued turn state", "script", WEB,
              [_npm(), "run", "check:composer"], None),
        Suite("web-project-session-binding",
              "web project session binding controller", "script", WEB,
              [_npm(), "run", "check:project-session-binding"], None),
        Suite("web-markdown-contract", "web markdown inline parser", "script", WEB,
              [_npm(), "run", "check:markdown"], None),
        Suite("web-panel-fold-contract",
              "web transcript fold skips queue bookkeeping events", "script", WEB,
              [_npm(), "run", "check:panel-fold"], None),
        Suite("web-pending-approvals-contract",
              "web pending approvals inbox + resolve contract", "script", WEB,
              [_npm(), "run", "check:pending-approvals"], None),
        Suite("web-route-scene-contract",
              "web site route scene mapping (/ty renders as /app)", "script", WEB,
              [_npm(), "run", "check:route-scene"], None),
        Suite("web-usage-contract", "web usage formatting helpers", "script", WEB,
              [_npm(), "run", "check:usage"], None),
        Suite("web-error-classify-contract",
              "web 413 classifies as too_large with its own panel copy", "script", WEB,
              [_npm(), "run", "check:error-classify"], None),
        # Slow device CI workers take 13 to 15 min for this file, above the 900 s default.
        Suite("web-version-restore-proof",
              "web /app version restore browser proof", "script", WEB,
              [_npm(), "run", "proof:version-restore"], None, timeout_s=1800),
        Suite("web-version-restore-proof-2",
              "web /app version restore lock-recovery browser proof", "script", WEB,
              [_npm(), "run", "proof:version-restore-2"], None, timeout_s=1800),
        # The daily authoring cap refuses with 429 (CONTRACT-ADDENDUM §17). The
        # only thing standing between that refusal and a red "Couldn't author
        # the tool" is api.js tagging quota_kind=="daily_author"; nothing else
        # covered that, so a rename on either side would have shipped silently.
        Suite("web-author-quota-gate",
              "web daily authoring 429 renders a calm QuotaGate", "script", WEB,
              [_npm(), "run", "proof:author-quota-gate"], None),
        # Async authoring lifecycle: resume-one-exact-revision, pointer scoping,
        # poll-URL guards, and failure visibility (a failed stage renders the
        # server's error.message instead of an eternal authoring spinner).
        Suite("web-async-author-stage",
              "web async authoring stage lifecycle + failure visibility", "script", WEB,
              [_npx(), "--no-install", "playwright", "test", "--config", "playwright.config.mjs",
               "e2e/async-author-stage.spec.mjs", "--workers=2"], None),
        Suite("server-tenant-mcp-fake-oauth", "server app-hosted OAuth pins", "pytest", SERVER,
              _py_pytest("tests/test_tenant_mcp_fake_oauth.py"), 17),
        Suite("server-tenant-mcp-egress", "server tenant MCP egress refusals", "pytest", SERVER,
              _py_pytest("tests/test_tenant_mcp_egress.py"), 26),
        Suite("server-solar-solve-failure-metric", "server tests/test_solar_solve_failure_metric.py", "pytest", SERVER, _py_pytest("tests/test_solar_solve_failure_metric.py"), 15),
        # #213: server test files registered from the measured sweep; floors are the passed counts of each file run alone.
        Suite("server-annotation-routes", "server tests/test_annotation_routes.py", "pytest", SERVER,
              _py_pytest("tests/test_annotation_routes.py"), 19),
        Suite("server-annotation-source-authority", "server tests/test_annotation_source_authority.py", "pytest", SERVER,
              _py_pytest("tests/test_annotation_source_authority.py"), 25),
        Suite("server-app-conversation-routes", "server tests/test_app_conversation_routes.py", "pytest", SERVER,
              _py_pytest("tests/test_app_conversation_routes.py"), 1),
        Suite("server-approval-policy", "server tests/test_approval_policy.py", "pytest", SERVER,
              _py_pytest("tests/test_approval_policy.py"), 30),
        Suite("server-arlo-lab-inputs", "server tests/test_arlo_lab_inputs.py", "pytest", SERVER,
              _py_pytest("tests/test_arlo_lab_inputs.py"), 23, uses_database=True),
        Suite("server-arlo-review", "server tests/test_arlo_review.py", "pytest", SERVER,
              _py_pytest("tests/test_arlo_review.py"), 20),
        Suite("server-author-live-harness", "server tests/test_author_live_harness.py", "pytest", SERVER,
              _py_pytest("tests/test_author_live_harness.py"), 1),
        Suite("server-broker-blank-dwg", "server tests/test_broker_blank_dwg.py", "pytest", SERVER,
              _py_pytest("tests/test_broker_blank_dwg.py"), 18),
        Suite("server-build-queue", "server tests/test_build_queue.py", "pytest", SERVER,
              _py_pytest("tests/test_build_queue.py"), 86),
        Suite("server-device-bridge-contract", "server tests/test_device_bridge_contract.py", "pytest", SERVER,
              _py_pytest("tests/test_device_bridge_contract.py"), 8),
        Suite("server-device-auth", "server tests/test_device_auth.py", "pytest", SERVER,
              _py_pytest("tests/test_device_auth.py"), 19),
        Suite("server-device-relay", "server tests/test_device_relay.py", "pytest", SERVER,
              _py_pytest("tests/test_device_relay.py"), 56),
        Suite("server-devices-router", "server tests/test_devices_router.py", "pytest", SERVER,
              _py_pytest("tests/test_devices_router.py"), 60),
        Suite("server-device-tools", "server tests/test_device_tools.py", "pytest", SERVER,
              _py_pytest("tests/test_device_tools.py"), 52),
        Suite("device-agent-tests", "device-agent tests", "pytest", REPO / "device-agent",
              _py_pytest("tests"), 71),
        # 48 collected: 24 SQLite cases and 24 PostgreSQL twins.
        Suite("server-device-store", "server tests/test_device_store.py", "pytest", SERVER,
              _py_pytest("tests/test_device_store.py"), 24, uses_database=True,
              database_skip_reasons=(r"platform DB unreachable: DATABASE_URL unset",)),
        Suite("server-builds-route", "server tests/test_builds_route.py", "pytest", SERVER,
              _py_pytest("tests/test_builds_route.py"), 10),
        # TCM-08 pooled AWS lines split by the Environment tag: hermetic (fake ce client), exact count.
        Suite("server-cost-pooled", "server tests/test_cost_pooled.py", "pytest", SERVER,
              _py_pytest("tests/test_cost_pooled.py"), 13),
        Suite("server-cad-timing-client-delivery", "server tests/test_cad_timing_client_delivery.py", "pytest", SERVER,
              _py_pytest("tests/test_cad_timing_client_delivery.py"), 6, uses_database=True,
              database_skip_reasons=(r"DATABASE_URL is required for PostgreSQL job tests",)),
        Suite("server-cad-versions", "server tests/test_cad_versions.py", "pytest", SERVER,
              _py_pytest("tests/test_cad_versions.py"), 21),
        Suite("server-campaign-native-developer-bridge", "server tests/test_campaign_native_developer_bridge.py", "pytest", SERVER,
              _py_pytest("tests/test_campaign_native_developer_bridge.py"), 40),
        Suite("server-campaign-product-execution", "server tests/test_campaign_product_execution.py", "pytest", SERVER,
              _py_pytest("tests/test_campaign_product_execution.py"), 30),
        Suite("server-campaign-release-service", "server tests/test_campaign_release_service.py", "pytest", SERVER,
              _py_pytest("tests/test_campaign_release_service.py"), 3),
        Suite("server-cat-oracle", "server tests/test_cat_oracle.py", "pytest", SERVER,
              _py_pytest("tests/test_cat_oracle.py"), 17),
        Suite("server-change-classifier", "server tests/test_change_classifier.py", "pytest", SERVER,
              _py_pytest("tests/test_change_classifier.py"), 164),
        Suite("server-checkpoints", "server tests/test_checkpoints.py", "pytest", SERVER,
              _py_pytest("tests/test_checkpoints.py"), 6),
        # TCM-05 cost transparency storage snapshots: hermetic (tmp_path roots), exact count.
        Suite("server-cost-storage", "server tests/test_cost_storage.py", "pytest", SERVER,
              _py_pytest("tests/test_cost_storage.py"), 15),
        Suite("server-codeql-barrier-literals", "server tests/test_codeql_barrier_literals.py", "pytest", SERVER,
              _py_pytest("tests/test_codeql_barrier_literals.py"), 9),
        Suite("server-completion-broker-file-route", "server tests/test_completion_broker_file_route.py", "pytest", SERVER,
              _py_pytest("tests/test_completion_broker_file_route.py"), 38),
        Suite("server-conversation-fence", "server tests/test_conversation_fence.py", "pytest", SERVER,
              _py_pytest("tests/test_conversation_fence.py"), 2),
        Suite("server-conversation-telemetry", "server tests/test_conversation_telemetry.py", "pytest", SERVER,
              _py_pytest("tests/test_conversation_telemetry.py"), 15),
        Suite("server-converse-registry", "server tests/test_converse_registry.py", "pytest", SERVER,
              _py_pytest("tests/test_converse_registry.py"), 12),
        Suite("server-deployment-identity-live", "server tests/test_deployment_identity_live.py", "pytest", SERVER,
              _py_pytest("tests/test_deployment_identity_live.py"), 59),
        Suite("server-developer-jobs-transport", "server tests/test_developer_jobs_transport.py", "pytest", SERVER,
              _py_pytest("tests/test_developer_jobs_transport.py"), 36),
        Suite("server-drawing-authority-cutover-marker", "server tests/test_drawing_authority_cutover_marker.py", "pytest", SERVER,
              _py_pytest("tests/test_drawing_authority_cutover_marker.py"), 3),
        Suite("server-drawing-identity", "server tests/test_drawing_identity.py", "pytest", SERVER,
              _py_pytest("tests/test_drawing_identity.py"), 4),
        Suite("server-egress-guard-telemetry", "server tests/test_egress_guard_telemetry.py", "pytest", SERVER,
              _py_pytest("tests/test_egress_guard_telemetry.py"), 9),
        Suite("server-engine-corpus-harness", "server tests/test_engine_corpus_harness.py", "pytest", SERVER,
              _py_pytest("tests/test_engine_corpus_harness.py"), 24),
        Suite("server-broker-metering-crash-window", "server tests/test_broker_metering_crash_window.py", "pytest", SERVER,
              _py_pytest("tests/test_broker_metering_crash_window.py"), 25),
        Suite("server-drawings-cross-tenant-canary", "server tests/test_drawings_cross_tenant_canary.py", "pytest", SERVER,
              _py_pytest("tests/test_drawings_cross_tenant_canary.py"), 10),
        Suite("server-router-authz-negative", "server tests/test_router_authz_negative.py", "pytest", SERVER,
              _py_pytest("tests/test_router_authz_negative.py"), 102),
        Suite("server-operator-router-authz-negative", "server tests/test_operator_router_authz_negative.py", "pytest", SERVER,
              _py_pytest("tests/test_operator_router_authz_negative.py"), 106),
        Suite("server-mutation-scope-diff", "server tests/test_mutation_scope_diff.py", "pytest", SERVER,
              _py_pytest("tests/test_mutation_scope_diff.py"), 20),
        # Registered WITH the file, per the #29 fix-then-register rule. The
        # style receipt (colour, linetype, lineweight, block children) beside
        # the geometry receipt above; hermetic, identity adapter only, no
        # compiled engine. Floor 24 = 8 unparametrized tests + 8 entity, 4
        # block-child and 4 normalization parametrizations.
        Suite("server-export-style-fidelity", "server tests/test_export_style_fidelity.py", "pytest", SERVER,
              _py_pytest("tests/test_export_style_fidelity.py"), 24),
        Suite("server-engine-selector", "server tests/test_engine_selector.py", "pytest", SERVER,
              _py_pytest("tests/test_engine_selector.py"), 4),
        Suite("server-error-guidance-contract", "server tests/test_error_guidance_contract.py", "pytest", SERVER,
              _py_pytest("tests/test_error_guidance_contract.py"), 2),
        Suite("server-glug-adoption", "server tests/test_glug_adoption.py", "pytest", SERVER,
              _py_pytest("tests/test_glug_adoption.py"), 20),
        Suite("server-glug-executor", "server tests/test_glug_executor.py", "pytest", SERVER,
              _py_pytest("tests/test_glug_executor.py"), 28),
        Suite("server-glug-jobs", "server tests/test_glug_jobs.py", "pytest", SERVER,
              _py_pytest("tests/test_glug_jobs.py"), 6),
        Suite("server-glug-live-adapters", "server tests/test_glug_live_adapters.py", "pytest", SERVER,
              _py_pytest("tests/test_glug_live_adapters.py"), 6),
        Suite("server-glug-routes", "server tests/test_glug_routes.py", "pytest", SERVER,
              _py_pytest("tests/test_glug_routes.py"), 12),
        Suite("server-image-turns", "server tests/test_image_turns.py", "pytest", SERVER,
              _py_pytest("tests/test_image_turns.py"), 15),
        Suite("server-project-material-images", "server tests/test_project_material_images.py", "pytest", SERVER,
              _py_pytest("tests/test_project_material_images.py"), 13),
        Suite("server-project-material-inspection", "server tests/test_project_material_inspection.py", "pytest", SERVER,
              _py_pytest("tests/test_project_material_inspection.py"), 134),
        Suite("server-project-video-materials", "server bounded private video decoder", "pytest", SERVER,
              _py_pytest("tests/test_project_video_materials.py"), 19),
        Suite("server-project-video-authoring", "server native video source adapter", "pytest", SERVER,
              _py_pytest("tests/test_project_video_authoring.py"), 9),
        Suite("server-project-video-packaging", "server video decoder packaging and conditional real cage", "pytest", SERVER,
              _py_pytest("tests/test_project_video_packaging.py"), 1,
              allowed_skip_reasons=(r"No real containment proof: platform=.+, uid=.+, missing_tools=\[.*\]",)),
        Suite("server-project-reference-materials", "server tests/test_project_reference_materials.py", "pytest", SERVER,
              _py_pytest("tests/test_project_reference_materials.py"), 40,
              uses_database=True, db_gated=True, database_skip_reasons=(
                  r"requires managed or verified canonical disposable PostgreSQL producer",)),
        Suite("server-lab-corpus-executor", "server pinned corpus evaluator and durable job custody", "pytest", SERVER,
              _unprivileged_pytest("tests/test_lab_corpus_executor.py"), 14,
              uses_database=True, db_gated=True),
        # Uses job-private PG16 through test_lab_corpus_executor.private_pg, with the same unprivileged launcher and database flags as server-lab-corpus-executor.
        Suite("server-project-drawing-write", "server C01 project drawing.write producer on a private PostgreSQL project", "pytest", SERVER,
              _unprivileged_pytest("tests/test_project_drawing_write.py"), 9,
              uses_database=True, db_gated=True),
        Suite("server-project-string-tags", "server project string tags on a private PostgreSQL project", "pytest", SERVER,
              _unprivileged_pytest("tests/test_project_string_tags.py"), 48,
              uses_database=True, db_gated=True),
        Suite("server-project-authored-write", "server authored project drawing.write producer on a private PostgreSQL project", "pytest", SERVER,
              _unprivileged_pytest("tests/test_project_authored_write.py"), 54,
              uses_database=True, db_gated=True),
        Suite("server-solar-string-tags", "server tests/test_solar_string_tags.py", "pytest", SERVER,
              _py_pytest("tests/test_solar_string_tags.py"), 82),
        # BSP43 accepted focused floors; run through the normal server CI rail.
        Suite("server-project-solar-materialization", "server canonical physical layout publication", "pytest", SERVER,
              _py_pytest("tests/test_project_solar_materialization.py"), 30, uses_database=True),
        Suite("server-solar-native-layout-dxf", "server native Solar layout serialization", "pytest", SERVER,
              _py_pytest("tests/test_solar_native_layout_dxf.py"), 35,
              allowed_skip_reasons=(r"could not import 'ezdxf\.recover': .*",)),
        Suite("server-project-checkout-custody", "server private project checkout custody", "pytest", SERVER,
              _py_pytest("tests/test_project_checkout_custody.py"), 35),
        Suite("server-conversational-project-write", "server canonical conversational project write", "pytest", SERVER,
              _py_pytest("tests/test_conversational_project_write.py"), 31),
        Suite("server-canonical-solve-approval", "server canonical solve approval policy", "pytest", SERVER,
              _py_pytest("tests/test_canonical_solve_approval.py"), 6),
        Suite("server-conversational-project-solve", "server canonical conversational project solve", "pytest", SERVER,
              _py_pytest("tests/test_conversational_project_solve.py"), 15),
        Suite("server-native-project-authoring", "server fixed Native source authoring", "pytest", SERVER,
              _py_pytest("tests/test_native_project_authoring.py"), 31),
        Suite("server-native-project-routes", "server authenticated Native source routes", "pytest", SERVER,
              _py_pytest("tests/test_native_project_routes.py"), 55),
        Suite("server-browser-project-flow", "server shared Browser source flow", "pytest", SERVER,
              _py_pytest("tests/test_browser_project_flow.py"), 35),
        Suite("server-browser-project-routes", "server public Browser source routes", "pytest", SERVER,
              _py_pytest("tests/test_browser_project_routes.py"), 18),
        Suite("server-browser-source-error-serializer", "server closed Browser source diagnostics", "pytest", SERVER,
              _py_pytest("tests/test_browser_source_error_serializer.py"), 6),
        Suite("server-b02-initializer-failure", "server B02 initializer diagnostic contract", "pytest", SERVER,
              _py_pytest("tests/test_b02_initializer_failure_offline.py"), 7),
        Suite("server-b02-native-initializer-failure", "server B02 Native initializer diagnostic contract", "pytest", SERVER,
              _py_pytest("tests/test_b02_native_source_failure_offline.py") + ["tests/test_b02_native_initializer_route.py"], 6),
        Suite("server-browser-project-authoring", "server tests/test_browser_project_authoring.py", "pytest", SERVER,
              _py_pytest("tests/test_browser_project_authoring.py"), 30),
        Suite("server-browser-project-source-export", "server verified Browser source export", "pytest", SERVER,
              _py_pytest("tests/test_browser_project_source_export.py"), 31),
        Suite("server-browser-static-preview", "server private Browser static preview", "pytest", SERVER,
              _py_pytest("tests/test_browser_static_preview.py"), 12),
        Suite("server-browser-static-build", "server private Browser build and status", "pytest", SERVER,
              _py_pytest("tests/test_browser_static_build.py"), 21),
        Suite("server-project-solaredge", "server SolarEdge producers and missing-report recovery", "pytest", SERVER,
              _py_pytest("tests/test_project_solaredge.py")
              + ["tests/test_s02_report_blob_recovery.py"], 64),
        Suite("server-project-preview-source", "server tests/test_project_preview_source.py", "pytest", SERVER,
              _py_pytest("tests/test_project_preview_source.py"), 87),
        Suite("server-instant-artifact-registry", "server tests/test_instant_artifact_registry.py", "pytest", SERVER,
              _py_pytest("tests/test_instant_artifact_registry.py"), 5),
        Suite("server-instant-session-wiring", "server tests/test_instant_session_wiring.py", "pytest", SERVER,
              _py_pytest("tests/test_instant_session_wiring.py"), 11),
        Suite("server-ios-ship-callback-listener", "server tests/test_ios_ship_callback_listener.py", "pytest", SERVER,
              _py_pytest("tests/test_ios_ship_callback_listener.py"), 3),
        Suite("server-ios-ship-provider", "server tests/test_ios_ship_provider.py", "pytest", SERVER,
              _py_pytest("tests/test_ios_ship_provider.py"), 41),
        Suite("server-ios-ship-router", "server tests/test_ios_ship_router.py", "pytest", SERVER,
              _py_pytest("tests/test_ios_ship_router.py"), 18),
        Suite("server-ios-surface-bridge", "server tests/test_ios_surface_bridge.py", "pytest", SERVER,
              _py_pytest("tests/test_ios_surface_bridge.py"), 32),
        Suite("server-ios-surface-contract", "server tests/test_ios_surface_contract.py", "pytest", SERVER,
              _py_pytest("tests/test_ios_surface_contract.py"), 41),
        Suite("server-aps-docs-redaction", "server tests/test_aps_docs_redaction.py", "pytest", SERVER,
              _py_pytest("tests/test_aps_docs_redaction.py"), 6),
        Suite("server-ios-surface-e2e-harness", "server tests/test_ios_surface_e2e_harness.py", "pytest", SERVER,
              _py_pytest("tests/test_ios_surface_e2e_harness.py"), 5),
        Suite("server-mcp-gateway-telemetry", "server tests/test_mcp_gateway_telemetry.py", "pytest", SERVER,
              _py_pytest("tests/test_mcp_gateway_telemetry.py"), 20),
        Suite("server-mcp-status", "server tests/test_mcp_status.py", "pytest", SERVER,
              _py_pytest("tests/test_mcp_status.py"), 4),
        Suite("server-mcp-tool-projection", "server tests/test_mcp_tool_projection.py", "pytest", SERVER,
              _py_pytest("tests/test_mcp_tool_projection.py"), 6),
        Suite("server-integration-turn-grants", "encrypted Studio turn grant unit checks", "pytest", SERVER,
              _py_pytest("tests/test_integration_turn_grant_crypto.py")
              + ["tests/test_integration_turn_grant_store.py", "tests/test_integration_config.py"], 103),
        Suite("server-integration-turn-grant-capture", "accepted direct turn custody", "pytest", SERVER,
              _py_pytest("tests/test_integration_turn_grant_capture.py"), 1),
        Suite("server-integration-turn-grant-lifecycle", "exact turn custody cleanup", "pytest", SERVER,
              _py_pytest("tests/test_integration_turn_grant_lifecycle.py"), 1),
        Suite("server-integration-tools", "turn-bound integration read endpoints", "pytest", SERVER,
              _py_pytest("tests/test_integration_tool_service.py")
              + ["tests/test_integration_tool_routes.py", "tests/test_integration_original_import.py", "tests/test_x03_material_provenance.py",
                 "tests/test_x03_action_discovery.py", "tests/test_x03_action_discovery_author.py", "tests/test_x03_material_selection_author.py",
                  "tests/test_x03_material_revision_author.py",
                  "tests/test_x03_material_array_diff_author.py",
                  "tests/test_x03_material_three_way_author.py", "tests/test_x03_dataset_iterator_ownership_author.py", "tests/test_x03_dataset_async_iterator_author.py", "tests/test_x03_dataset_request_isolation_author.py", "tests/test_x03_dataset_deadline_author.py", "tests/test_x03_dataset_scan_interleave_author.py", "tests/test_x03_dataset_row_bytes_author.py", "tests/test_x03_dataset_cursor_types_author.py", "tests/test_x03_dataset_cursor_redaction_author.py", "tests/test_x03_dataset_field_collision_author.py", "tests/test_x03_dataset_close_failure_author.py", "tests/test_x03_dataset_iterator_failure_author.py", "tests/test_x03_dataset_page_alias_author.py", "tests/test_x03_dataset_schema_drift_author.py", "tests/test_x03_dataset_projection_author.py", "tests/test_x03_dataset_sort_null_author.py", "tests/test_x03_dataset_filter_author.py", "tests/test_x03_dataset_cursor_budget_author.py", "tests/test_x03_dataset_page_budget_author.py", "tests/test_x03_dataset_sort_ties_author.py", "tests/test_x03_dataset_cancel_author.py", "tests/test_x03_dataset_late_failure_author.py", "tests/test_x03_dataset_empty_page_author.py", "tests/test_x03_dataset_cursor_binding_author.py", "tests/test_x03_dataset_identity_author.py", "tests/test_x03_dataset_snapshot_author.py",
                  "tests/test_x03_material_trailing_json_author.py", "tests/test_x03_material_noop_author.py", "tests/test_x03_material_nonfinite_author.py", "tests/test_x03_material_control_chars_author.py", "tests/test_x03_material_exponent_author.py", "tests/test_x03_material_newlines_author.py", "tests/test_x03_material_bom_author.py", "tests/test_x03_material_encoding_author.py", "tests/test_x03_material_surrogate_author.py", "tests/test_x03_material_import_budget_author.py", "tests/test_x03_material_test_equality_author.py", "tests/test_x03_material_root_replace_author.py", "tests/test_x03_material_duplicate_keys_author.py", "tests/test_x03_material_pointer_decode_author.py", "tests/test_x03_material_index_author.py", "tests/test_x03_material_patch_budget_author.py", "tests/test_x03_material_move_cycle_author.py", "tests/test_x03_material_patch_guard_author.py", "tests/test_x03_material_copy_isolation_author.py", "tests/test_x03_material_patch_order_author.py", "tests/test_x03_material_numeric_author.py", "tests/test_x03_material_unicode_author.py", "tests/test_x03_material_null_author.py", "tests/test_x03_action_schema_cache_author.py", "tests/test_x03_action_metaschema_author.py", "tests/test_x03_action_contains_bounds_author.py", "tests/test_x03_action_legacy_tuple_author.py", "tests/test_x03_action_schema_immutability_author.py", "tests/test_x03_action_error_budget_author.py", "tests/test_x03_action_base_uri_author.py", "tests/test_x03_action_integer_type_author.py", "tests/test_x03_action_vocabulary_author.py", "tests/test_x03_action_read_write_author.py", "tests/test_x03_action_format_author.py", "tests/test_x03_action_ref_uri_author.py", "tests/test_x03_action_content_author.py", "tests/test_x03_action_anchor_collision_author.py", "tests/test_x03_action_dynamic_refs_author.py", "tests/test_x03_action_annotations_author.py", "tests/test_x03_action_regex_budget_author.py", "tests/test_x03_action_dialect_author.py", "tests/test_x03_action_property_names_author.py", "tests/test_x03_action_dependent_schemas_author.py", "tests/test_x03_action_branch_budget_author.py", "tests/test_x03_action_unevaluated_items_author.py", "tests/test_x03_action_unevaluated_author.py", "tests/test_x03_action_string_length_author.py", "tests/test_x03_action_boolean_schema_author.py", "tests/test_x03_action_enum_author.py", "tests/test_x03_action_pattern_author.py", "tests/test_x03_action_decimal_schema_author.py", "tests/test_x03_action_array_schema_author.py", "tests/test_x03_action_conditional_author.py", "tests/test_x03_action_refs_author.py", "tests/test_x03_action_combinator_author.py", "tests/test_x03_action_extra_fields_author.py", "tests/test_x03_action_schema_author.py", "tests/test_x03_action_revocation_author.py", "tests/test_x03_role_action_author.py", "tests/test_x03_project_dataset_discovery.py",
                 "tests/test_x03_dataset_discovery_author.py"], 41),
        Suite("server-integration-element-save", "turn-bound native element saves", "pytest", SERVER,
              _py_pytest("tests/test_integration_element_save.py") + ["tests/test_x03_recipe_revision.py", "tests/test_x03_recipe_edit_author.py",
                  "tests/test_x03_batch_recipe_author.py",
                  "tests/test_x03_recipe_retry_author.py",
                  "tests/test_x03_recipe_aba_author.py",
                  "tests/test_x03_recipe_journal_links_author.py", "tests/test_x03_recipe_commit_cancel_author.py", "tests/test_x03_recipe_key_unicode_author.py", "tests/test_x03_recipe_journal_permission_author.py", "tests/test_x03_recipe_same_key_race_author.py", "tests/test_x03_recipe_journal_time_author.py", "tests/test_x03_recipe_journal_write_fault_author.py", "tests/test_x03_recipe_journal_duplicate_keys_author.py", "tests/test_x03_recipe_journal_swap_author.py", "tests/test_x03_recipe_journal_binding_author.py", "tests/test_x03_recipe_journal_budget_author.py", "tests/test_x03_recipe_journal_version_author.py", "tests/test_x03_recipe_recovery_access_author.py", "tests/test_x03_recipe_key_order_author.py", "tests/test_x03_recipe_retry_scope_author.py", "tests/test_x03_recipe_journal_corruption_author.py", "tests/test_x03_recipe_restart_author.py", "tests/test_x03_recipe_precommit_author.py", "tests/test_x03_recipe_delete_race_author.py", "tests/test_x03_recipe_key_collision_author.py", "tests/test_x03_recipe_concurrent_author.py"], 4),
        Suite("server-integration-browser", "verified browser dataset bridge", "pytest", SERVER,
              _py_pytest("tests/test_integration_browser.py"), 51),
        Suite("server-integration-browser-derivation", "finite browser derivation transport", "pytest", SERVER,
              _py_pytest("tests/test_integration_browser_derivation.py"), 15),
        Suite("server-integration-browser-mount", "application browser bridge admission", "pytest", SERVER,
              _py_pytest("tests/test_integration_browser_mount.py"), 25),
        # This proof owns an EMPTY named disposable database. Never alias the
        # general gate DSN to it. opt_in_env normally accepts boolean flags;
        # a present dedicated DSN selects this suite directly instead.
        Suite("server-integration-turn-grants-postgres", "disposable PostgreSQL grant isolation", "pytest", SERVER,
              _py_pytest("tests/test_integration_turn_grant_postgres.py"), 1,
              opt_in_env=("" if os.environ.get("INTEGRATION_GRANT_TEST_DATABASE_URL", "").strip()
                          else "INTEGRATION_GRANT_TEST_DATABASE_URL")),
        Suite("server-integration-project-turn-postgres", "real project producer PostgreSQL custody", "pytest", SERVER,
              _py_pytest("tests/test_integration_project_turn_postgres.py"), 1,
              allowed_skip_reasons=(r"INTEGRATION_GRANT_TEST_DATABASE_URL absent: PostgreSQL isolation unverified",),
              opt_in_env=("" if os.environ.get("INTEGRATION_GRANT_TEST_DATABASE_URL", "").strip()
                          else "INTEGRATION_GRANT_TEST_DATABASE_URL")),
        Suite("server-multi-claude-grants", "server tests/test_multi_claude_grants.py", "pytest", SERVER,
              _py_pytest("tests/test_multi_claude_grants.py"), 1),
        Suite("server-plan-first", "server tests/test_plan_first.py", "pytest", SERVER,
              _py_pytest("tests/test_plan_first.py"), 3),
        Suite("server-plan-job-spine", "server tests/test_plan_job_spine.py", "pytest", SERVER,
              _py_pytest("tests/test_plan_job_spine.py"), 6),
        Suite("server-project-repository-edit-contract-freeze", "server tests/test_project_repository_edit_contract_freeze.py", "pytest", SERVER,
              _py_pytest("tests/test_project_repository_edit_contract_freeze.py"), 31),
        Suite("server-project-repository-edit-primitives", "server tests/test_project_repository_edit_primitives.py", "pytest", SERVER,
              _py_pytest("tests/test_project_repository_edit_primitives.py"), 33),
        Suite("server-project-repository-edit-router", "server tests/test_project_repository_edit_router.py", "pytest", SERVER,
              _py_pytest("tests/test_project_repository_edit_router.py"), 18),
        Suite("server-project-repository-edit-state", "server tests/test_project_repository_edit_state.py", "pytest", SERVER,
              _py_pytest("tests/test_project_repository_edit_state.py"), 7),
        Suite("server-project-session-consumers", "server tests/test_project_session_consumers.py", "pytest", SERVER,
              _py_pytest("tests/test_project_session_consumers.py"), 6),
        Suite("server-project-session-queue-recovery", "server tests/test_project_session_queue_recovery.py", "pytest", SERVER,
              _py_pytest("tests/test_project_session_queue_recovery.py"), 3),
        Suite("server-project-session-routes", "server tests/test_project_session_routes.py", "pytest", SERVER,
              _py_pytest("tests/test_project_session_routes.py"), 10),
        Suite("server-publication-requests", "server tests/test_publication_requests.py", "pytest", SERVER,
              _py_pytest("tests/test_publication_requests.py"), 16),
        Suite("server-question-required", "server tests/test_question_required.py", "pytest", SERVER,
              _py_pytest("tests/test_question_required.py"), 1),
        Suite("server-receipts-endpoint", "server tests/test_receipts_endpoint.py", "pytest", SERVER,
              _py_pytest("tests/test_receipts_endpoint.py"), 96),
        Suite("server-reconcile-authority-incremental", "server tests/test_reconcile_authority_incremental.py", "pytest", SERVER,
              _py_pytest("tests/test_reconcile_authority_incremental.py"), 14),
        Suite("server-reconcile-authority-source-schema", "server tests/test_reconcile_authority_source_schema.py", "pytest", SERVER,
              _py_pytest("tests/test_reconcile_authority_source_schema.py"), 7),
        Suite("server-request-journal", "server tests/test_request_journal.py", "pytest", SERVER,
              _py_pytest("tests/test_request_journal.py"), 22),
        Suite("server-project-execution-context", "server tests/test_project_execution_context.py", "pytest", SERVER,
              _py_pytest("tests/test_project_execution_context.py"), 26),
        Suite("server-roles", "server tests/test_roles.py", "pytest", SERVER,
              _py_pytest("tests/test_roles.py"), 22),
        Suite("server-sample-dxf-asset", "server tests/test_sample_dxf_asset.py", "pytest", SERVER,
              _py_pytest("tests/test_sample_dxf_asset.py"), 2),
        # TCM-07 vendor and subscription cost schedule: hermetic, exact count.
        Suite("server-cost-vendors", "server tests/test_cost_vendors.py", "pytest", SERVER,
              _py_pytest("tests/test_cost_vendors.py"), 15),
        Suite("server-save-plan-version", "server tests/test_save_plan_version.py", "pytest", SERVER,
              _py_pytest("tests/test_save_plan_version.py"), 39),
        Suite("server-version-plan-route", "server tests/test_version_plan_route.py", "pytest", SERVER,
              _py_pytest("tests/test_version_plan_route.py"), 26),
        Suite("server-tool-envelopes", "server tests/test_tool_envelopes.py", "pytest", SERVER,
              _py_pytest("tests/test_tool_envelopes.py"), 14),
        Suite("server-online-signer", "server tests/test_online_signer.py", "pytest", SERVER,
              _py_pytest("tests/test_online_signer.py"), 15,
              allowed_skip_reasons=(r"no signed v1 JSON fixture exists in the specified directories",)),
        Suite("server-branch-package-check", "server tests/test_branch_package_check.py", "pytest", SERVER,
              _py_pytest("tests/test_branch_package_check.py"), 35),
        Suite("server-branch-dev-publish", "server tests/test_branch_dev_publish.py", "pytest", SERVER,
              _py_pytest("tests/test_branch_dev_publish.py"), 40),
        Suite("server-build-plan", "server tests/test_build_plan.py", "pytest", SERVER, _py_pytest("tests/test_build_plan.py"), 40),
        Suite("server-inline-authoring-flags", "server tests/test_inline_authoring_flags.py", "pytest", SERVER, _py_pytest("tests/test_inline_authoring_flags.py"), 40),
        Suite("server-customization-branch-target", "server tests/test_customization_branch_target.py", "pytest", SERVER,
              _py_pytest("tests/test_customization_branch_target.py"), 40),
        Suite("server-customization-inline-review", "server tests/test_customization_inline_review.py", "pytest", SERVER,
              _py_pytest("tests/test_customization_inline_review.py"), 36),
        Suite("server-customization-stage-status-inline", "server tests/test_customization_stage_status_inline.py", "pytest", SERVER,
              _py_pytest("tests/test_customization_stage_status_inline.py"), 46),
        Suite("server-customization-tool-target-store", "server tests/test_customization_tool_target_store.py", "pytest", SERVER,
              _py_pytest("tests/test_customization_tool_target_store.py"), 20),
        Suite("server-branch-dev-catalog", "server tests/test_branch_dev_catalog.py", "pytest", SERVER,
              _py_pytest("tests/test_branch_dev_catalog.py"), 13),
        Suite("server-branch-sync-receipts", "server tests/test_branch_sync_receipts.py", "pytest", SERVER,
              _py_pytest("tests/test_branch_sync_receipts.py"), 37),
        Suite("server-branch-run-receipts", "server tests/test_branch_run_receipts.py", "pytest", SERVER,
              _py_pytest("tests/test_branch_run_receipts.py"), 25),
        Suite("server-tenant-catalog", "server tests/test_tenant_catalog.py", "pytest", SERVER,
              _py_pytest("tests/test_tenant_catalog.py"), 25),
        Suite("server-workspace-identity-echo", "server tests/test_workspace_identity_echo.py", "pytest", SERVER,
              _py_pytest("tests/test_workspace_identity_echo.py"), 16),
        Suite("server-tenant-plugin-check", "server tests/test_tenant_plugin_check.py", "pytest", SERVER, _py_pytest("tests/test_tenant_plugin_check.py"), 25),
        Suite("server-tenant-publish", "server tests/test_tenant_publish.py", "pytest", SERVER,
              _py_pytest("tests/test_tenant_publish.py"), 25),
        Suite("server-search", "server tests/test_search.py", "pytest", SERVER,
              _py_pytest("tests/test_search.py"), 9),
        Suite("server-session-fanout", "server tests/test_session_fanout.py", "pytest", SERVER,
              _py_pytest("tests/test_session_fanout.py"), 10),
        Suite("server-sessions-list", "server tests/test_sessions_list.py", "pytest", SERVER,
              _py_pytest("tests/test_sessions_list.py"), 11),
        Suite("server-ship-skills-telemetry", "server tests/test_ship_skills_telemetry.py", "pytest", SERVER,
              _py_pytest("tests/test_ship_skills_telemetry.py"), 13),
        Suite("server-skills-catalog", "server tests/test_skills_catalog.py", "pytest", SERVER,
              _py_pytest("tests/test_skills_catalog.py"), 12),
        Suite("server-start-leaf-harness-config", "server tests/test_start_leaf_harness_config.py", "pytest", SERVER,
              _py_pytest("tests/test_start_leaf_harness_config.py"), 8),  # 2026-10-13: PP-3A1 measured +2.
        Suite("server-swallowed-failures", "server tests/test_swallowed_failures.py", "pytest", SERVER,
              _py_pytest("tests/test_swallowed_failures.py"), 27),
        Suite("server-tab-close-reap", "server tests/test_tab_close_reap.py", "pytest", SERVER,
              _py_pytest("tests/test_tab_close_reap.py"), 50),
        Suite("server-telemetry-sink-firehose", "server tests/test_telemetry_sink_firehose.py", "pytest", SERVER,
              _py_pytest("tests/test_telemetry_sink_firehose.py"), 33),
        Suite("server-template-clone", "server tests/test_template_clone.py", "pytest", SERVER,
              _py_pytest("tests/test_template_clone.py"), 20),
        Suite("server-template-e2e", "server tests/test_template_e2e.py", "pytest", SERVER,
              _py_pytest("tests/test_template_e2e.py"), 7),
        Suite("server-template-fence", "server tests/test_template_fence.py", "pytest", SERVER,
              _py_pytest("tests/test_template_fence.py"), 9),
        Suite("server-template-pinning", "server tests/test_template_pinning.py", "pytest", SERVER,
              _py_pytest("tests/test_template_pinning.py"), 25),
        Suite("server-template-roles-read", "server tests/test_template_roles_read.py", "pytest", SERVER,
              _py_pytest("tests/test_template_roles_read.py"), 17),
        Suite("server-template-roles-revocation", "server tests/test_template_roles_revocation.py", "pytest", SERVER,
              _py_pytest("tests/test_template_roles_revocation.py"), 17),
        Suite("server-template-roles-write", "server tests/test_template_roles_write.py", "pytest", SERVER,
              _py_pytest("tests/test_template_roles_write.py"), 35),
        Suite("server-template-undo", "server tests/test_template_undo.py", "pytest", SERVER,
              _py_pytest("tests/test_template_undo.py"), 15),
        Suite("server-template-write", "server tests/test_template_write.py", "pytest", SERVER,
              _py_pytest("tests/test_template_write.py"), 41),
        Suite("server-tool-publication-policy", "server tests/test_tool_publication_policy.py", "pytest", SERVER,
              _py_pytest("tests/test_tool_publication_policy.py"), 13),
        Suite("server-tool-record-fields", "server tests/test_tool_record_fields.py", "pytest", SERVER,
              _py_pytest("tests/test_tool_record_fields.py"), 42),
        # Record 1: complete catalog metadata snapshot validation.
        Suite("server-tool-record-fields-snapshot", "server tool record fields snapshot", "pytest", SERVER,
              _py_pytest("tests/test_tool_record_fields_snapshot.py"), 5),
        Suite("server-tool-validate-structural", "server tests/test_tool_validate_structural.py", "pytest", SERVER,
              _py_pytest("tests/test_tool_validate_structural.py"), 52),
        Suite("server-turn-queue", "server tests/test_turn_queue.py", "pytest", SERVER,
              _py_pytest("tests/test_turn_queue.py"), 16),
        # TCM-09a cost transparency: publish the monthly share ledger and GET /api/cost.
        # Hermetic (tmp_path stores, in-process minimal app), exact count.
        Suite("server-cost-publish-api", "server tests/test_cost_publish_api.py", "pytest", SERVER,
              _py_pytest("tests/test_cost_publish_api.py"), 16),
        Suite("server-version-source-ref", "server tests/test_version_source_ref.py", "pytest", SERVER,
              _py_pytest("tests/test_version_source_ref.py"), 22),
        Suite("server-write-path-telemetry", "server tests/test_write_path_telemetry.py", "pytest", SERVER,
              _py_pytest("tests/test_write_path_telemetry.py"), 9),
        # Browser proofs from studio-lanes-20260930 (lanes C, stu2-d, stu2-h, the
        # lifecycle panel, the iOS ship surface, the viewer grid toggle). One row
        # per Playwright config; every config derives its dev server port from
        # LEAF_NATIVE_GATE_WORKER, and the web-tree lock serialises them in a run.
        Suite("web-studio-panels-proof", "web campaign, recovery, workspace-create, grid and Studio UX browser proofs",
              "script", WEB,
              [_npx(), "--no-install", "playwright", "test", "--config", "playwright.config.mjs",
               "e2e/campaign-panel.spec.mjs", "e2e/recovery-controls.spec.mjs",
               "e2e/workspace-create-no-prompt.spec.mjs", "e2e/viewer-grid-toggle.spec.mjs",
               "e2e/studio-ux-regressions.spec.mjs",
               # Isolated test contexts use 2 workers on the same CI device;
               # other suites retain their own worker limits.
               "--workers=2"], None),
        Suite("web-studio-panels-proof-2", "web project page editor browser proof",
              "script", WEB,
              [_npx(), "--no-install", "playwright", "test", "--config", "playwright.config.mjs",
               "e2e/project-page-editor.spec.mjs", "--workers=2"], None),
        Suite("web-lifecycle-panel-proof", "web mounted project lifecycle panel browser proof", "script", WEB,
              [_npx(), "--no-install", "playwright", "test", "--config", "playwright.lifecycle.config.mjs",
               "e2e/project-lifecycle-panel.spec.mjs", "--workers=2"], None),
        Suite("web-ios-ship-surface-proof", "web iOS ship surface flag-off and flag-on browser proof",
              "script", WEB,
              [_npx(), "--no-install", "playwright", "test", "--config", "playwright.ios.config.mjs",
               "e2e/ios-ship-surface.spec.mjs", "--workers=1"], None),
        # Placed after the isolated browser proofs so its combined postgres + web-tree
        # locks do not head-of-line block isolated browsers behind earlier postgres suites.
        Suite("web-link-service-flow", "web managed link service OAuth flow", "script", WEB,
              [_npx(), "--no-install", "playwright", "test", "--config", "playwright.local.config.mjs",
               "e2e/local/link-service-flow.spec.mjs", "e2e/local/trust-state.spec.mjs", "--workers=1"], None,
              uses_database=True, db_gated=True),
        Suite("web-page-service-smoke", "page editor real HTTP and PostgreSQL", "script", WEB,
              [_npx(), "--no-install", "playwright", "test", "--config",
               "playwright.page-service.config.mjs", "--workers=1"], None,
              uses_database=True, db_gated=True, requires_linux=True, timeout_s=600),
        Suite("web-build", "web production build", "script", WEB,
              [_npm(), "run", "build", "--", "--reuse-ci-prebuilt"], None),
        # --- containerized harness smoke (census #13) — OPT-IN --- #
        # Builds + boots the real compose stack (broker+harness+app, mock agent)
        # and proves the authed app->harness hop, durable grant/tenant volumes,
        # and secret-free logs. Needs Docker + compose >= 2.24 and several minutes
        # on a cold image cache, so it only runs when LEAF_CONTAINER_SMOKE=1.
        Suite("harness-container-smoke", "harness container smoke (compose)", "script",
              REPO, [sys.executable, "scripts/harness-container-smoke.py"], None,
              opt_in_env="LEAF_CONTAINER_SMOKE", timeout_s=1800),
        # --- web presenter-kit demo gate --- #
        # This runner had ZERO references to web/, so web/'s golden-path demo
        # scripts (test/check_routes.mjs, test/check_integration.mjs,
        # scripts/check_author.mjs, check_writeloop.mjs, check_tourscript.mjs)
        # had no automated consumer at all. dispatch/run-local-ci.sh's demo-gate
        # bucket is the purpose-built adapter for exactly those oracles and was
        # never wired to anything; this row is that wiring. It also runs the vite
        # build with a >=2-JS-chunk assertion, the offline pre-flight, and the
        # authored-tool registry probe, so it is slower than a plain suite.
        Suite("web-demo-gate", "web dispatch/run-local-ci.sh --only demo-gate", "script",
              REPO, [_bash(), "dispatch/run-local-ci.sh", "--only", "demo-gate"], None,
              timeout_s=1200),
        Suite("studio-walk-regressions", "studio walk strict regressions", "script",
              REPO, ["node", "web/e2e/regressions/runGate.mjs"], None,
              timeout_s=720),
        # 2026-10-11: sip-r3c deterministic multi-add acceptance floor: 12 server rows.
        Suite("server-sip-r3c-multi-add", "server canonical Solar deterministic multi-add",
              "pytest", SERVER, _py_pytest("tests/test_sip_r3c_multi_add.py"), 12),
        # 2026-10-11: sip-r3c PostgreSQL acceptance floor: six rows, executed in CI.
        Suite("platform-sip-r3c-multi-add", "platform canonical Solar deterministic multi-add",
              "pytest", REPO / "platform", _py_pytest("tests/test_sip_r3c_multi_add.py"), 6,
              uses_database=True, db_gated=True,
              database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",
              )),
        # 2026-10-11: sip-r3d conductor acceptance floor: twelve server rows.
        Suite("server-sip-r3d-conductors", "server canonical Solar conductors",
              "pytest", SERVER, _py_pytest("tests/test_sip_r3d_conductors.py"), 12),
        # 2026-10-13: R3e-2 canonical grouping acceptance: twelve server and six PostgreSQL rows.
        Suite("server-sip-r3e-groups", "server canonical Solar grouping",
              "pytest", SERVER, _py_pytest("tests/test_sip_r3e_groups.py"), 12),
        Suite("platform-sip-r3e-groups", "platform canonical Solar grouping",
              "pytest", REPO / "platform", _py_pytest("tests/test_sip_r3e_groups.py"), 6,
              uses_database=True, db_gated=True,
              database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",
              )),
        Suite("server-sip-r14-evidence", "server canonical Solar pure sizing evidence",
              "pytest", SERVER, _py_pytest("tests/test_sip_r14_evidence.py"), 28),
        Suite("server-sip-r14-admission", "server canonical Solar sizing admission",
              "pytest", SERVER, _py_pytest("tests/test_sip_r14_admission.py"), 8),
        Suite("server-sip-r14-worker", "server canonical Solar sizing worker",
              "pytest", SERVER, _py_pytest("tests/test_sip_r14_worker.py"), 34),
        Suite("server-sip-r14-proof", "server canonical Solar sizing custody proof",
              "pytest", SERVER, _py_pytest("tests/test_sip_r14_proof.py"), 36),
        # 2026-12-04: S3 project-scope Branch import, four server rows; placed after the
        # r14 block so the frozen r3e and r14 registration orders stay contiguous.
        Suite("server-sip-r3f-branch-import", "server canonical Solar Branch import",
              "pytest", SERVER, _py_pytest("tests/test_sip_r3f_branch_import.py"), 4),
        Suite("server-solar-module-catalog", "server authenticated Solar module catalog proxy",
              "pytest", SERVER, _py_pytest("tests/test_solar_module_catalog.py"), 56),
        Suite("server-w1c-solve-proposal", "server canonical Solar solve proposal",
              "pytest", SERVER, _py_pytest("tests/test_w1c_solve_proposal.py"), 31),
        Suite("server-w1c-commit-solve", "server canonical Solar commit solve",
              "pytest", SERVER, _py_pytest("tests/test_w1c_commit_solve.py"), 42),
        # 2026-10-11: sip-r3d PostgreSQL acceptance floor: six conductor rows.
        Suite("platform-sip-r3d-conductors", "platform canonical Solar conductors",
              "pytest", REPO / "platform", _py_pytest("tests/test_sip_r3d_conductors.py"), 6,
              uses_database=True, db_gated=True,
              database_skip_reasons=(
                  r"PostgreSQL integration test requires DATABASE_URL",
              )),
    ]
    return suites


# --------------------------------------------------------------------------- #
# env hygiene: strip cross-contaminating toggles so each suite sees defaults
# --------------------------------------------------------------------------- #
_ENV_DENYLIST = (
    "PYTHONSAFEPATH",
    "LEAF_AUTH_LIVE", "APS_LIVE", "APS_CRED", "JOBS_DB", "SESSIONS_DB", "JOB_MAX_S",
    "LEAF_STORE_DIR", "LEAF_ENTITLEMENTS_FILE", "LEAF_AUTHOR_HARNESS_URL",
    "LEAF_CONVERSE_HARNESS_URL",
    "LEAF_AUTHOR_LLM", "LEAF_TENANTS_DIR", "LEAF_TENANT_REPO", "BROKER_URL",
    "BROKER_LEDGER", "BROKER_TENANTS",
    "LEAF_CALLBACK_SECRET", "LEAF_CALLBACK_URL", "LEAF_CALLBACK_PRIMARY",
    "LEAF_CALLBACK_MAX_AGE_S",
    "LEAF_SANDBOX", "LEAF_SANDBOX_TIMEOUT_S", "LEAF_E2B_HELPER", "E2B_API_KEY",
    "LEAF_AUTHOR_SANDBOX_PROVIDER", "LEAF_TOOL_SANDBOX_PROVIDER",
    "LEAF_AUTHORED_EXECUTION", "E2B_API_KEY_FILE", "LEAF_SANDBOX_BROKER_HOST",
    # harness F5 caller-auth + agent-mock toggles: ambient values would 401 (or
    # fake out) the hermetic harness suites, which pin these per-test instead.
    "LEAF_HARNESS_AUTH", "LEAF_HARNESS_SECRET", "LEAF_AGENT_MOCK", "LEAF_GRANT_STORE",
    # gate-runner fault injection (see run_suite) must never leak into nested
    # runners or suite children.
    "LEAF_GATE_FAULT_INJECT",
    "LEAF_GATE_BROWSER_SUITE", "LEAF_CI_WEB_FAMILY_REQUIRED", "LEAF_CI_BROWSER_REQUIRED",
    "LEAF_BATCH_TINY_PYTEST",
    # The gate's own database contract. run_suite injects the DSN as
    # DATABASE_URL into uses_database/db_gated suites only; every other child
    # stays hermetic, and no nested runner inherits the require flag.
    "LEAF_GATE_DATABASE_URL", "LEAF_GATE_REQUIRE_DATABASE",
)


def clean_env() -> dict:
    env = dict(os.environ)
    for k in _ENV_DENYLIST:
        env.pop(k, None)
    env["PY_COLORS"] = "0"
    env["PYTHONIOENCODING"] = "utf-8"
    if process_capture_enabled():
        env = scrub_process_capture_env(env)
    return env


def _text(value) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else value


def encoded_suite_id(suite_id: str) -> str:
    return quote(suite_id, safe="").replace(".", "%2E") or "%00"


_READ_AUDIT_LOCK = threading.Lock()


def read_audit_reason(suite: Suite) -> str:
    if suite.kind != "pytest":
        return "not pytest"
    if "-I" in suite.argv:
        return "isolated launcher (-I)"
    if "pytest" not in suite.argv:
        return "pytest token missing"
    return ""


def record_unaudited(suite: Suite, reason: str) -> None:
    """Best-effort evidence, one row per suite even across retries and workers."""
    if suite.read_audit_dir is None:
        return
    try:
        with _READ_AUDIT_LOCK:
            directory = Path(suite.read_audit_dir)
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / "unaudited.jsonl"
            if path.exists() and any(json.loads(line).get("suite_id") == suite.id
                                     for line in path.read_text(encoding="utf-8").splitlines()):
                return
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"suite_id": suite.id, "reason": reason}) + "\n")
    except Exception:
        pass  # Evidence failures never change a suite's verdict.


def read_audit_command(suite: Suite, argv: List[str], trace_env: dict,
                       attempt: int) -> List[str]:
    """Commit audit injection only after setup succeeds; inert unless requested."""
    if suite.read_audit_dir is None:
        return argv
    reason = read_audit_reason(suite)
    if reason:
        record_unaudited(suite, reason)
        return argv
    try:
        output = Path(suite.read_audit_dir).resolve() / encoded_suite_id(suite.id) / str(attempt)
        output.mkdir(parents=True, exist_ok=True)
        inherited = trace_env.get("PYTHONPATH", os.environ.get("PYTHONPATH", ""))
        audit_env = {
            "LEAF_READ_AUDIT_DIR": str(output),
            "LEAF_READ_AUDIT_ROOT": str(REPO),
            "PYTHONPATH": str(SCRIPTS_DIR / "ci") + (os.pathsep + inherited if inherited else ""),
        }
        command = argv + ["-p", "read_audit"]
        trace_env.update(audit_env)
        return command
    except Exception as exc:
        record_unaudited(suite, f"audit setup failed: {type(exc).__name__}")
        return argv


PROCESS_CAPTURE_DECODE_BUDGET_S = 1800
PROCESS_CAPTURE_TERMINATE_GRACE_S = 45
# Isolated Python omits the script directory; explicitly load the trusted helpers.
CAPTURE_WRAPPER = ("import sys; sys.path.insert(0, sys.argv.pop(1)); "
                   "from trace_supervisor import main; sys.exit(main())")


def process_capture_enabled() -> bool:
    context = os.environ.get("LEAF_PROCESS_CAPTURE_CONTEXT")
    output = os.environ.get("LEAF_PROCESS_CAPTURE_OUT")
    return bool(context and output and Path(context).is_file() and
                Path(output).is_dir() and os.access(output, os.W_OK))


# Suites that run strace themselves: ptrace cannot nest, so wrapping them makes every case fail
# with tracer_nonzero_exit (capture build ab0b70fc, 2026-11-01). They stay unmapped and always run.
PROCESS_CAPTURE_EXEMPT = frozenset({"ci-trace-smoke-linux"})


def process_capture_eligible(suite: Suite) -> bool:
    return suite.kind == "pytest" and suite.id not in PROCESS_CAPTURE_EXEMPT


def scrub_process_capture_env(env: dict) -> dict:
    env = dict(env)
    env.pop("LEAF_PROCESS_CAPTURE_CONTEXT", None)
    env.pop("LEAF_PROCESS_CAPTURE_OUT", None)
    return env


def capture_spawn(suite: Suite, attempt: int, command, trace_env: dict):
    if not (process_capture_enabled() and process_capture_eligible(suite)):
        return None
    output = (Path(os.environ["LEAF_PROCESS_CAPTURE_OUT"]).resolve() /
              encoded_suite_id(suite.id) / str(attempt))
    output.mkdir(parents=True, exist_ok=True)
    suites_file = output / "capture-suites.json"
    suites_file.unlink(missing_ok=True)
    trace_env["LEAF_PROCESS_CAPTURE_DIR"] = str(output)
    trusted = os.environ.get("LEAF_TRUSTED_CI_DIR") or str(SCRIPTS_DIR / "ci")
    return ([sys.executable, "-I", "-B", "-c", CAPTURE_WRAPPER, trusted,
             "run", "--context", str(Path(os.environ["LEAF_PROCESS_CAPTURE_CONTEXT"]).resolve()),
             "--out", str(output), "--suites-file", str(suites_file), "--sink", "file",
             "--spool-quota-bytes", "8589934592", "--", *command], output)


_SUITE_MEMORY_RUN = subprocess.run


def _suite_memory_helper():
    # Optional and path-specific: catalog-only copies need no ci package.
    spec = importlib.util.spec_from_file_location(
        "leaf_gate_suite_memory", SCRIPTS_DIR / "ci" / "measure_suite_memory.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _SuiteMemoryObserver:
    def __init__(self):
        self.peak = None
        self.samples = 0
        self.reason = "process_not_observed"
        self.caveats = []
        self.thread = None
        self.stop = threading.Event()
        self.sampler = None
        try:
            if sys.platform != "linux" or not Path("/proc/self/statm").is_file():
                self.reason = "unsupported_platform"
                return
            helper = _suite_memory_helper()
            self.caveats = helper.CAVEATS
            self.sampler_type = helper.TreeSampler
            self.reason = None
        except Exception:
            self.reason = "helper_unavailable"

    def _sample(self):
        try:
            rss = self.sampler.sample()
            # Vanished/inaccessible processes must not become a valid zero peak.
            if rss > 0:
                self.peak = max(self.peak or 0, rss)
                self.samples += 1
        except Exception:
            self.reason = "sample_failed"

    def _observe(self):
        try:
            self._sample()
            while not self.stop.wait(0.25):
                if self.reason:
                    break
                self._sample()
            self._sample()  # Final sample, without polling or reaping the child.
        except Exception:
            self.reason = "monitor_failed"

    def start(self, proc):
        try:
            self.sampler = self.sampler_type(proc.pid)
            self.thread = threading.Thread(target=self._observe,
                                           name="leaf-suite-memory", daemon=True)
            self.thread.start()
        except Exception:
            self.reason = "monitor_start_failed"

    def finish(self):
        try:
            self.stop.set()
            if self.thread is not None and self.thread.ident is not None:
                self.thread.join(timeout=1.0)
                if self.thread.is_alive():
                    self.reason = "monitor_stop_failed"
            if not self.samples and not self.reason:
                self.reason = "no_samples"
        except Exception:
            self.reason = "monitor_stop_failed"


def _run_memory_observed(command, observer, **kwargs):
    """subprocess.run's lifecycle for the runner's capture_output kwargs (Linux)."""
    timeout = kwargs.pop("timeout")
    kwargs.pop("capture_output")
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs) as proc:
        observer.start(proc)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            # POSIX communicate already attached the partial output to the error.
            proc.wait()
            raise
        except BaseException:
            proc.kill()
            raise
        return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def run_memory_command(suite, attempt, spawn, *args, **kwargs):
    if os.environ.get("LEAF_GATE_MEM") != "1":
        return spawn(*args, **kwargs)
    observer = _SuiteMemoryObserver()
    exit_code = 127
    try:
        if (not observer.reason and spawn is not _SUITE_MEMORY_RUN
                and spawn is not _SUITE_MEMORY_CAPTURE):
            observer.reason = "custom_spawn"
        if observer.reason:
            result = spawn(*args, **kwargs)
        elif spawn is _SUITE_MEMORY_CAPTURE:
            result = spawn(*args, _memory_observer=observer, **kwargs)
        else:
            result = _run_memory_observed(*args, observer=observer, **kwargs)
        exit_code = result.returncode
        return result
    except subprocess.TimeoutExpired:
        exit_code = 124
        raise
    finally:
        observer.finish()
        record = {
            "schema": "leaf.ci.suite-memory.v1", "suite": suite.id,
            "attempt": attempt, "exit_code": exit_code,
            "sampled_peak_rss_bytes": None if observer.reason else observer.peak,
            "sample_count": observer.samples, "platform": sys.platform,
            "measurement_caveats": observer.caveats,
        }
        if observer.reason:
            record["unavailable_reason"] = observer.reason
        try:
            print("\nLEAF_SUITE_MEMORY " + json.dumps(record, sort_keys=True), flush=True)
        except Exception:
            pass  # A telemetry sink failure cannot affect suite execution.


def run_capture_command(command, _memory_observer=None, **kwargs):
    """Let the supervisor forward TERM and finish its receipt before escalation."""
    timeout = kwargs.pop("timeout")
    kwargs.pop("capture_output")
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs) as proc:
        if _memory_observer is not None:
            _memory_observer.start(proc)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                stdout, stderr = proc.communicate(timeout=PROCESS_CAPTURE_TERMINATE_GRACE_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout, stderr = proc.communicate()
            raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr)
        return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


_SUITE_MEMORY_CAPTURE = run_capture_command


def capture_attempt_evidence(output: Path, rc: int) -> tuple[dict, int]:
    paths = sorted((output / "reports").glob("trace-receipt-*.json"))
    evidence = {"process_capture_receipt": str(paths[0]) if len(paths) == 1 else None,
                "process_capture_exit_status": rc, "process_capture_errors": []}
    try:
        if len(paths) != 1:
            raise ValueError("receipt_unavailable")
        receipt = json.loads(paths[0].read_text(encoding="utf-8"))
        evidence["process_capture_errors"] = receipt.get("capture_errors", [])
        code = receipt.get("command_exit_code")
        if type(code) is int and rc != 124:
            rc = code
        evidence["process_capture_command_exit_status"] = code
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        evidence["process_capture_errors"] = [f"receipt_unavailable:{type(exc).__name__}"]
    return evidence, rc


def suite_trace_env(suite: Suite, log_dir: Path, attempt: int) -> dict:
    """Attribute each child, including children which cannot load Python hooks."""
    output = log_dir.resolve() / "test-reports" / encoded_suite_id(suite.id) / str(attempt)
    env = {
        "LEAF_READSET_SUITE": suite.id,
        "LEAF_READSET_ATTEMPT": str(attempt),
        "LEAF_READSET_RUN": os.environ.get("LEAF_READSET_RUN", os.environ.get("CODEBUILD_BUILD_ID", "")),
        "LEAF_TEST_REPORT_DIR": str(output),
    }
    if "LEAF_READSET_DIR" in os.environ:
        env["LEAF_READSET_DIR"] = os.environ["LEAF_READSET_DIR"]
        env["LEAF_READSET_ROOT"] = os.environ.get("LEAF_READSET_ROOT", str(REPO))
    return env


def reporting_command(suite: Suite, argv: List[str], trace_env: dict) -> List[str]:
    """Add reporting only; pytest selection remains at the runner's suite level."""
    argv = [os.fsdecode(word) for word in argv]
    trusted = os.environ.get("LEAF_TRUSTED_CI_DIR")
    capturing = process_capture_enabled() and process_capture_eligible(suite)
    panels = suite.id in _STUDIO_PANELS_SUITES
    if not trusted and not capturing and not panels:
        return argv
    directory = Path(trusted) if trusted else SCRIPTS_DIR / "ci"
    output = Path(trace_env["LEAF_TEST_REPORT_DIR"])
    output.mkdir(parents=True, exist_ok=True)
    # S8c (measured 2026-09-25, proofs E3 and 148574c1): the shadow plugin's per-test outcome path costs about 150 ms per
    # test in CI (a 356-test suite 0.5 s -> 54 s), so pytest loads it only on tracing builds, where the parent carries
    # LEAF_READSET_DIR. PR and merge-group suites run plain pytest; their attempt records stay reporting-incomplete.
    corpus_launcher = str(SCRIPTS_DIR / "ci/run_unprivileged_pytest.py") in argv
    if suite.kind == "pytest" and "pytest" in argv and ("-I" not in argv or corpus_launcher) and (os.environ.get("LEAF_READSET_DIR") or capturing):
        if capturing and not trusted:
            trace_env["PYTHONPATH"] = str(directory) + (os.pathsep + os.environ["PYTHONPATH"]
                                                       if os.environ.get("PYTHONPATH") else "")
        # Report-only inputs deliberately cannot enable the core's module filter.
        decision = output / "report-only.json"
        catalog = output / "report-catalog.json"
        decision.write_text(json.dumps({"schema": "leaf.ci.selection-decision.v1",
                                       "execution_mode": "full", "selection_mode": "full",
                                       "apply_filter": False, "reasons": []}), encoding="utf-8")
        catalog.write_text(json.dumps({"schema": "leaf.ci.test-catalog.v1",
                                      "kind": "pytest", "suites": []}), encoding="utf-8")
        # S9b: one token per option. xdist workers pre-parse the raw argv before -p registers --leaf-*, so a
        # separate value reads as a positional path, moves the rootdir and silently defeats --deselect.
        return argv + ["-p", "pytest_selection", "--leaf-output=" + str(output),
                       "--leaf-repo=" + trace_env.get("LEAF_READSET_ROOT", str(REPO)),
                       "--leaf-selection=" + str(decision), "--leaf-catalog=" + str(catalog)]
    if suite.kind == "vitest":
        try:
            reporter = suite.cwd.resolve() / "node_modules" / ".leaf-ci" / "vitest-leaf.mjs"
            reporter.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(directory / reporter.name, reporter)
        except Exception as exc:
            trace_env["LEAF_TEST_REPORT_INCOMPLETE_REASON"] = f"reporter_copy_failed:{type(exc).__name__}"
            return argv
        # npm forwards these after '--'; retain Vitest's normal count reporter.
        extra = [] if "--" in argv or "vitest" in argv else ["--"]
        return argv + extra + ["--reporter=default", "--reporter=" + str(reporter)]
    if "playwright" in argv and "test" in argv:
        # CLI reporters are retained. With a config, append through a wrapper so
        # its HTML reporter and output paths survive as well as console parsing.
        command = list(argv)
        additions = ([str(directory / "playwright-leaf.mjs")] if trusted or capturing else [])
        if panels:
            additions.append(str((WEB / "e2e/panelsTimingReporter.mjs").resolve()))
        for index, word in enumerate(command):
            if word.startswith("--reporter="):
                reporters = list(dict.fromkeys(word.split("=", 1)[1].split(",") + additions))
                command = command[:index] + command[index + 1:]
                command.append("--reporter=" + ",".join(reporters))
                return command
            if word == "--reporter" and index + 1 < len(command):
                reporters = list(dict.fromkeys(command[index + 1].split(",") + additions))
                command = command[:index] + command[index + 2:]
                command.append("--reporter=" + ",".join(reporters))
                return command
        if "--config" in command:
            index = command.index("--config") + 1
            config = (suite.cwd / command[index]).resolve()
            wrapper = output / "playwright-reporting.config.mjs"
            wrapper.write_text(
                "import config from " + json.dumps(config.as_uri()) + ";\n"
                "import { resolve, isAbsolute } from 'node:path';\n"
                "const base = " + json.dumps(str(config.parent)) + ";\n"
                "const rebase = value => isAbsolute(value) ? value : resolve(base, value);\n"
                "const paths = item => { const copy = {...item};\n"
                "  for (const key of ['testDir', 'outputDir', 'snapshotDir', 'tsconfig'])\n"
                "    if (typeof copy[key] === 'string') copy[key] = rebase(copy[key]);\n"
                "  return copy; };\n"
                "const entries = typeof config.reporter === 'string'\n"
                "  ? [[config.reporter]] : (config.reporter || [['list']]);\n"
                "const reporters = entries.map(([name, options]) => {\n"
                "  if (name.startsWith('.')) name = rebase(name);\n"
                "  if (options?.outputFolder) options = {...options, outputFolder: rebase(options.outputFolder)};\n"
                "  return options ? [name, options] : [name]; });\n"
                "for (const name of " + json.dumps(additions) + ")\n"
                "  if (!reporters.some(entry => entry[0] === name)) reporters.push([name]);\n"
                # Playwright resolves webServer.cwd against the config file, which now lives in the report directory.
                "const server = item => ({...item, cwd: rebase(item.cwd || '.')});\n"
                "export default {...paths(config), testDir: rebase(config.testDir || '.'),\n"
                "  ...(config.projects ? {projects: config.projects.map(paths)} : {}),\n"
                "  ...(config.webServer ? {webServer: Array.isArray(config.webServer)\n"
                "    ? config.webServer.map(server) : server(config.webServer)} : {}),\n"
                "  reporter: reporters};\n",
                encoding="utf-8")
            command[index] = str(wrapper)
            return command
        return command + ["--reporter=" + ",".join(["list"] + additions)]
    return argv


def read_test_report(suite: Suite, log_dir: Path, attempt: int, status: str = "") -> dict:
    """Keep suite completion distinct from complete test-ID evidence."""
    directory = log_dir.resolve() / "test-reports" / encoded_suite_id(suite.id) / str(attempt)
    result = {"failed_test_ids": [], "test_ids": [], "collection_ids_sha256": None,
              "test_report_complete": False, "test_report_refs": [],
              "test_report_renamed_ids": 0,
              "test_id_granularity": "test"}
    if suite.kind in ("script", "tsc", "npm-audit"):
        result.update(test_report_complete=status in ("PASS", "FAIL"), test_id_granularity="suite")
        return result
    try:
        completions = sorted(directory.glob("completion-*.json"))
        if suite.kind == "pytest":
            if not completions:
                return result
            docs = [json.loads(path.read_text(encoding="utf-8")) for path in completions]
            manifests = [json.loads(path.read_text(encoding="utf-8"))
                         for path in sorted(directory.glob("collection-*.json"))]
            ids = {tid for doc in manifests for tid in doc["test_ids"]}
            rows = [row for doc in docs for row in doc["attempts"]]
            failed = {row["nodeid"] for row in rows
                      if row.get("attempt") == 1 and row["outcome"] in ("failed", "rerun")}
            complete = (bool(ids) and all(doc.get("completion_marker") is True and
                        doc.get("test_id_reporting_complete") is True and
                        doc.get("full_run_complete") is True for doc in docs) and
                        bool(manifests) and all(set(doc["test_ids"]) == ids for doc in manifests))
            result["test_ids"] = sorted(suite.id + "::" + tid for tid in ids)
            result["failed_test_ids"] = sorted(suite.id + "::" + tid for tid in failed)
            result["test_report_complete"] = complete
            result["test_report_refs"] = [str(path.relative_to(log_dir.resolve())) for path in completions]
        else:
            paths = sorted(directory.glob("tests-*.json"))
            if suite.kind == "vitest" and not paths:
                result.update(test_report_complete=status in ("PASS", "FAIL"), test_id_granularity="suite")
                return result
            docs = [json.loads(path.read_text(encoding="utf-8")) for path in paths]
            if docs:
                if any(doc.get("suite_id") != suite.id or doc.get("attempt") != attempt or
                       doc.get("schema") != "leaf.ci.test-report.v1" for doc in docs):
                    return result
                result["test_ids"] = sorted({tid for doc in docs for tid in doc["test_ids"]})
                result["failed_test_ids"] = sorted({tid for doc in docs for tid in doc["failed_test_ids"]})
                result["test_report_complete"] = bool(result["test_ids"]) and all(
                    doc.get("complete") is True for doc in docs)
                result["test_report_reasons"] = sorted({reason for doc in docs
                    for reason in doc.get("incomplete_reasons", [])})
                result["test_report_renamed_ids"] = sum(
                    int(doc.get("renamed_duplicate_ids", 0)) for doc in docs)
                result["test_report_refs"] = [str(path.relative_to(log_dir.resolve())) for path in paths]
        if result["test_ids"]:
            raw = json.dumps(result["test_ids"], sort_keys=True, separators=(",", ":"))
            result["collection_ids_sha256"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        result["test_report_complete"] = False
    return result


def record_attempt(result: Result, log_dir: Path, attempt: int) -> None:
    """Append before retries replace Result or add cumulative durations."""
    # Exhaustion has no new launcher outcome: its last QUEUED row is already
    # durable. Other results name the final physical attempt of the call.
    if result.queued_exhausted:
        return
    attempt += result.attempts - 1
    try:
        report = read_test_report(result.suite, log_dir, attempt, result.status)
        if result.test_report.get("test_report_incomplete_reasons"):
            report.update(result.test_report)
        if result.status == "SKIP" and (
                (result.skipped_by_gate == "db_gated" and result.suite.db_gated) or
                (result.skipped_by_gate == "opt_in_env" and result.suite.opt_in_env)):
            report.update(skipped_by_gate=result.skipped_by_gate, test_report_complete=True,
                          test_ids=[], failed_test_ids=[], collection_ids_sha256=None, test_report_refs=[])
        result.test_report = report
        row = dict(report, suite_id=result.suite.id, attempt=attempt,
                   status=result.status,
                   seconds=(result.attempt_seconds if result.attempt_seconds is not None
                            else result.seconds),
                   note=result.note, queued_seconds=result.queued_seconds,
                   run_id=os.environ.get("LEAF_READSET_RUN", ""),
                   log_path=(os.path.relpath(result.log_path, log_dir).replace("\\", "/")
                             if result.log_path else None))
        if getattr(result.suite, "pr_tier_mode", None) == "tier":
            row.update(mode="tier", execution_mode="tier", selection_mode="tier")
        if process_capture_eligible(result.suite):
            row.update(result.process_capture)
        readsets = Path(os.environ.get("LEAF_READSET_DIR", str(log_dir.resolve() / "readsets")))
        shards = sorted((readsets / encoded_suite_id(result.suite.id) / str(attempt)).glob("*.json"))
        row["readsets_ref"] = str(readsets / encoded_suite_id(result.suite.id) / str(attempt))
        row["trace_complete"] = False
        row["trace_incomplete_reasons"] = [
            "isolated_python" if "-I" in result.suite.argv else "missing_or_unsupported_trace"]
        if shards:
            try:
                traces = [json.loads(path.read_text(encoding="utf-8")) for path in shards]
                # sitecustomize records the absolute test-report directory.
                # Resolve it after the process exits, without changing capture.
                reports = log_dir.resolve() / "test-reports" / encoded_suite_id(result.suite.id) / str(attempt)
                attempt_files = sorted(reports.glob("attempts-*.jsonl"))
                outcome_path = shards[0].parent / "attempts.jsonl"
                outcome_path.write_bytes(b"".join(path.read_bytes() for path in attempt_files))
                outcome_ref = (Path("readsets") / encoded_suite_id(result.suite.id) /
                               str(attempt) / outcome_path.name).as_posix()
                for path, doc in zip(shards, traces):
                    if doc.get("outcomes_ref") == str(reports):
                        doc["outcomes_ref"] = outcome_ref
                        path.write_text(json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n",
                                        encoding="utf-8")
                row["trace_complete"] = all(doc.get("capture_complete") is True and
                                             doc.get("children_complete") is True and
                                             doc.get("suite_id") == result.suite.id and
                                             doc.get("run_id") == row["run_id"] for doc in traces)
                row["trace_incomplete_reasons"] = sorted({reason for doc in traces
                    for reason in doc.get("incomplete_reasons", [])})
            except (OSError, ValueError, TypeError, AttributeError):
                row["trace_incomplete_reasons"] = ["unreadable_trace"]
        directory = log_dir / "attempts"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (encoded_suite_id(result.suite.id) + ".jsonl")
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    except Exception as exc:
        # Evidence failure cannot replace the existing gate verdict.
        result.test_report = {"test_report_complete": False}
        print(f"WARNING: attempt evidence unavailable for {result.suite.id}: {type(exc).__name__}",
              file=sys.stderr)


# --------------------------------------------------------------------------- #
# platform DB reachability probe (runs from REPO_PARENT to dodge the shadow)
# --------------------------------------------------------------------------- #
_PROBE = r"""
import sys
from pathlib import Path
dsn = None
import os
dsn = os.environ.get("DATABASE_URL")
if not dsn:
    envf = Path(sys.argv[1])
    if envf.exists():
        for line in envf.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("DATABASE_URL="):
                dsn = line.split("=", 1)[1].strip().strip('"').strip("'")
                break
if not dsn:
    print("NO_DSN"); sys.exit(3)
try:
    import psycopg
    with psycopg.connect(dsn, connect_timeout=8) as c:
        with c.cursor() as cur:
            cur.execute("select 1"); cur.fetchone()
    print("REACHABLE"); sys.exit(0)
except Exception as e:
    print("UNREACHABLE: %s: %s" % (type(e).__name__, str(e)[:160])); sys.exit(1)
"""


def _dsn_from_env_local() -> str:
    """DATABASE_URL from platform/.env.local ('' when absent) — the SAME file,
    key, and quoting rules the probe applies, so probe verdict and injected DSN
    can never disagree."""
    envf = REPO / "platform" / ".env.local"
    if not envf.exists():
        return ""
    for line in envf.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("DATABASE_URL="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def gate_database_url() -> str:
    """The DSN Postgres suites receive: LEAF_GATE_DATABASE_URL (the native CI's
    ephemeral server) wins over an ambient DATABASE_URL, which wins over
    platform/.env.local. '' when none resolves."""
    return (os.environ.get("LEAF_GATE_DATABASE_URL", "").strip()
            or os.environ.get("DATABASE_URL", "").strip()
            or _dsn_from_env_local())


def database_required() -> bool:
    """LEAF_GATE_REQUIRE_DATABASE=1 (native CI) turns an unreachable database
    into a FAIL row for every db_gated and uses_database suite, never a SKIP."""
    return os.environ.get("LEAF_GATE_REQUIRE_DATABASE", "").strip().lower() in (
        "1", "true", "yes", "on")


def probe_platform_db() -> tuple[bool, str, str]:
    """(reachable, message, dsn). The dsn is returned so db_gated suites can
    receive it as DATABASE_URL: the probe accepts a file-only DSN
    (platform/.env.local), but suites that gate themselves on the ENV VAR
    (server/tests/test_g1a_canonical_e2e.py's skipif) would then silently skip
    inside a green suite — probe REACHABLE must mean the suite actually runs.
    The probe connects with exactly the dsn it returns."""
    envf = REPO / "platform" / ".env.local"
    dsn = gate_database_url()
    env = clean_env()
    if dsn:
        env["DATABASE_URL"] = dsn
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _PROBE, str(envf)],
            cwd=str(REPO_PARENT), env=env,
            capture_output=True, text=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return False, "probe timed out (>30s)", dsn
    out = (proc.stdout + proc.stderr).strip().splitlines()
    msg = out[-1] if out else f"probe exit {proc.returncode}"
    return proc.returncode == 0, msg, dsn


# Applies every platform migration with the SAME mechanism the platform test
# fixtures use (platform/tests/conftest.py): the package loaded under the
# non-colliding alias leaf_platform, then db.apply_migration(). It runs in a
# child from REPO_PARENT so the stdlib-shadowing platform/ never reaches the
# runner process.
_MIGRATE = r"""
import importlib.util
import sys
from pathlib import Path
pkg = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location(
    "leaf_platform", pkg / "__init__.py", submodule_search_locations=[str(pkg)])
mod = importlib.util.module_from_spec(spec)
sys.modules["leaf_platform"] = mod
spec.loader.exec_module(mod)
from leaf_platform import db
db.apply_migration()
db.reset_pool()
print("MIGRATED")
"""

MIGRATE_TIMEOUT_S = 300
_MIGRATE_OUTPUT_TAIL = 8000  # chars of child output echoed on a failure


def gate_database_to_migrate() -> str:
    """The DSN the gate migrates before any suite runs, '' for none. Only a
    database the GATE owns qualifies: LEAF_GATE_DATABASE_URL, or (under
    LEAF_GATE_REQUIRE_DATABASE=1) the DSN probe_platform_db() reaches. A
    developer's ambient DATABASE_URL or platform/.env.local is never migrated
    by the runner on its own; an unreachable required database is left to the
    per-suite FAIL rows run_suite already writes."""
    explicit = os.environ.get("LEAF_GATE_DATABASE_URL", "").strip()
    if explicit:
        return explicit
    if database_required():
        ok, _msg, dsn = probe_platform_db()
        if ok and dsn:
            return dsn
    return ""


def migrate_gate_database(suites: List[Suite]) -> Optional[str]:
    """Migrate the gate's PostgreSQL ONCE, before any suite starts, so no
    suite's verdict depends on whether an earlier one happened to migrate.
    Returns None on success or when there is nothing to do (no gate database,
    or no selected suite touches one); otherwise the failure text, which the
    caller must treat as a failed run: suites never run against a
    half-migrated database. Bounded by MIGRATE_TIMEOUT_S."""
    if not any((s.db_gated or s.uses_database) and not s.db_deferred for s in suites):
        return None
    dsn = gate_database_to_migrate()
    if not dsn:
        return None
    env = clean_env()
    env["DATABASE_URL"] = dsn
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _MIGRATE, str(REPO / "platform")],
            cwd=str(REPO_PARENT), env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=MIGRATE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        out = (_text(exc.stdout) + _text(exc.stderr)).strip()
        return (f"gate database migration timed out after {MIGRATE_TIMEOUT_S}s"
                + (f"\n{out[-_MIGRATE_OUTPUT_TAIL:]}" if out else ""))
    except OSError as exc:
        return f"gate database migration could not start: {type(exc).__name__}: {exc}"
    elapsed = time.perf_counter() - t0
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        return (f"gate database migration failed (exit {proc.returncode}, "
                f"{elapsed:.1f}s)" + (f"\n{out[-_MIGRATE_OUTPUT_TAIL:]}" if out else ""))
    print(f"  gate database: platform migrations applied once in {elapsed:.1f}s")
    return None


# --------------------------------------------------------------------------- #
# PostgreSQL slot pool (WEB-P1-2)
# --------------------------------------------------------------------------- #
# Without a pool every db_gated / uses_database suite shares the one "postgres"
# lock, so the shard runs its Postgres suites one at a time. With a pool the
# migrated gate database is the TEMPLATE for up to PG_SLOTS_MAX - 1 clone
# databases (CREATE DATABASE <db>_s<k> TEMPLATE <db>, tens of ms each), and
# run_lanes() spreads eligible suites across "postgres" (slot 0, the original
# database) and "postgres-<k>" locks. Each lock still serializes its own slot,
# so no two suites ever share a database at once; the clones carry the migration
# ledger, so apply_migration() in suite fixtures is the same hash-checked no-op
# it is on the original. Only the gate-owned ephemeral server
# (LEAF_GATE_DATABASE_URL) is ever cloned; any failure falls back to one slot.
PG_SLOTS_ENV = "LEAF_PG_SLOTS"
PG_SLOTS_MAX = 4
# Connection budget per slot: the heaviest suites (demo sessions/provisioning)
# open a 20-thread barrier beside a 15-connection pool.
_PG_SLOT_CONNECTIONS = 30
_PG_SLOT_TIMEOUT_S = 120
_PG_DB_NAME_RE = re.compile(r"[a-z_][a-z0-9_]{0,50}")
# Markers of tests that verify the CANONICAL producer database by name
# (canonical_ci_pg in server/tests/test_project_drawing_editor.py and its
# importers). A suite reaching any such file stays on slot 0.
_PG_SLOT_PIN_MARKERS = ("canonical_ci_pg", "LEAF_CI_PG_DB", "leaf-ci-postgres")
# Slot DSNs, index 0 is the gate database itself; set once by main() before any
# suite starts. _PG_SLOT_BY_SUITE (suite id -> clone DSN) is written by
# run_lanes() before its workers start and only read afterwards.
_PG_SLOT_DSNS: List[str] = []
_PG_SLOT_BY_SUITE: dict = {}

# Creates the clone databases from the template. argv: dsn, template, names...
# Connects to the maintenance database so the template has no session open.
_PG_CLONE = r"""
import sys, time, json
import psycopg
from psycopg import errors, sql
from psycopg.conninfo import conninfo_to_dict
import os
dsn, template, names = os.environ["LEAF_PG_CLONE_DSN"], sys.argv[1], sys.argv[2:]
params = conninfo_to_dict(dsn)
params["dbname"] = "postgres"
params.setdefault("connect_timeout", 10)
with psycopg.connect(**params, autocommit=True) as conn:
    max_conn = int(conn.execute("SHOW max_connections").fetchone()[0])
    made = []
    for name in names:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
        for attempt in range(10):
            try:
                conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(name), sql.Identifier(template)))
                break
            except errors.ObjectInUse:
                if attempt == 9:
                    raise
                time.sleep(0.5)
        made.append(name)
print(json.dumps({"max_connections": max_conn, "made": made}))
"""


def resolve_pg_slot_count(jobs: int, mem_bytes: Optional[int]) -> int:
    """How many slot databases to ask for: 1 (no pool) unless the gate owns an
    ephemeral database (LEAF_GATE_DATABASE_URL) and runs suites in parallel.
    LEAF_PG_SLOTS (1..4) overrides the default min(4, jobs // 2), which is also
    held to one slot per 2 GiB of memory beyond the first 2 GiB."""
    if jobs <= 1 or not os.environ.get("LEAF_GATE_DATABASE_URL", "").strip():
        return 1
    raw = os.environ.get(PG_SLOTS_ENV, "").strip()
    if raw:
        if not raw.isdecimal() or not 1 <= int(raw) <= PG_SLOTS_MAX:
            print(f"  gate database: {PG_SLOTS_ENV}={raw!r} is not 1..{PG_SLOTS_MAX}; using 1 slot")
            return 1
        return min(int(raw), jobs)
    count = min(PG_SLOTS_MAX, max(1, jobs // 2))
    if mem_bytes is not None:
        count = min(count, max(1, mem_bytes // (2 * 1024 ** 3) - 1))
    return count


def _pg_slot_dsn(dsn: str, name: str) -> str:
    parts = urlparse(dsn)
    return parts._replace(path="/" + name).geturl()


def provision_pg_slots(count: int) -> List[str]:
    """Clone the migrated gate database into count - 1 slot databases and return
    every slot DSN, slot 0 first. Never raises: anything unexpected (a non-URL
    DSN, an odd database name, a clone error, too few connections) prints why
    and returns the single original slot. Bounded by _PG_SLOT_TIMEOUT_S."""
    dsn = os.environ.get("LEAF_GATE_DATABASE_URL", "").strip()
    if not dsn:
        return []
    if count <= 1:
        return [dsn]
    parts = urlparse(dsn)
    base = parts.path.lstrip("/")
    if parts.scheme not in ("postgresql", "postgres") or not _PG_DB_NAME_RE.fullmatch(base):
        print("  gate database: slot pool off (DSN is not a plain postgresql:// URL)")
        return [dsn]
    names = [f"{base}_s{k}" for k in range(1, count)]
    env = clean_env()
    env["LEAF_PG_CLONE_DSN"] = dsn  # env, not argv: a DSN may carry a password
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _PG_CLONE, base, *names],
            cwd=str(REPO_PARENT), env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=_PG_SLOT_TIMEOUT_S,
        )
        report = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.returncode == 0 else None
    except (subprocess.TimeoutExpired, OSError, ValueError, IndexError) as exc:
        print(f"  gate database: slot pool off ({type(exc).__name__}); one slot")
        return [dsn]
    if not isinstance(report, dict):
        tail = ((proc.stdout or "") + (proc.stderr or "")).strip()[-400:]
        print(f"  gate database: slot pool off (clone exit {proc.returncode}): {tail}")
        return [dsn]
    budget = max(1, int(report.get("max_connections", 0)) // _PG_SLOT_CONNECTIONS)
    made = [n for n in report.get("made", []) if n in names][:max(0, budget - 1)]
    slots = [dsn] + [_pg_slot_dsn(dsn, n) for n in made]
    print(f"  gate database: {len(slots)} slot database(s) "
          f"({len(made)} cloned from {base} in {time.perf_counter() - t0:.2f}s, "
          f"max_connections={report.get('max_connections')})")
    return slots


_PG_SLOT_PINNED_CACHE: list = []


def _pg_slot_pinned_files() -> frozenset:
    """Resolved test files that check the canonical producer database by name.
    Scanned once per run (run_lanes() runs once per phase)."""
    if _PG_SLOT_PINNED_CACHE:
        return _PG_SLOT_PINNED_CACHE[0]
    pinned = set()
    for tests in (REPO / "server" / "tests", REPO / "platform" / "tests"):
        for path in tests.rglob("*.py") if tests.is_dir() else ():
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if any(marker in text for marker in _PG_SLOT_PIN_MARKERS):
                pinned.add(path.resolve())
    _PG_SLOT_PINNED_CACHE.append(frozenset(pinned))
    return _PG_SLOT_PINNED_CACHE[0]


def pg_slot_eligible(suite: Suite, pinned: frozenset) -> bool:
    """A suite may move to a clone only if the gate hands it the database
    (db_gated / uses_database) and none of its targets reaches a test that
    checks the canonical producer database by name. Unparseable targets keep
    the suite on slot 0."""
    if not (suite.db_gated or suite.uses_database) or suite.db_deferred:
        return False
    cwd = Path(suite.cwd)
    for token in suite.argv[1:]:
        text = os.fsdecode(token)
        if text.startswith("-"):
            continue
        candidate = (cwd / text.split("::", 1)[0])
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            return False
        if resolved in pinned:
            return False
        if resolved.is_dir() and any(resolved in p.parents for p in pinned):
            return False
    return True


def assign_pg_slots(suites: List[Suite], locks: List[frozenset],
                    weight: List[float]) -> List[frozenset]:
    """Spread eligible "postgres" holders over the slot pool, heaviest first onto
    the least-loaded slot (LPT). Slot 0 keeps the "postgres" lock and the base
    DSN; slot k > 0 swaps it for "postgres-<k>" and records the clone DSN in
    _PG_SLOT_BY_SUITE. Returns the (possibly) rewritten locks; a no-op when the
    pool has one slot. O(n log n) in the number of Postgres suites."""
    slots = len(_PG_SLOT_DSNS)
    holders = [i for i, held in enumerate(locks) if "postgres" in held]
    if slots <= 1 or not holders:
        return locks
    pinned = _pg_slot_pinned_files()
    load = [0.0] * slots
    movable = []
    for i in holders:
        if pg_slot_eligible(suites[i], pinned):
            movable.append(i)
        else:
            load[0] += weight[i]
    out = list(locks)
    for i in sorted(movable, key=lambda i: (-weight[i], i)):
        slot = min(range(slots), key=lambda k: (load[k], k))
        load[slot] += weight[i]
        if slot:
            out[i] = (locks[i] - {"postgres"}) | {f"postgres-{slot}"}
            _PG_SLOT_BY_SUITE[suites[i].id] = _PG_SLOT_DSNS[slot]
        else:
            _PG_SLOT_BY_SUITE.pop(suites[i].id, None)
    return out


# --------------------------------------------------------------------------- #
# count parsing
# --------------------------------------------------------------------------- #
def _n(word: str, text: str) -> int:
    m = re.findall(rf"(\d+) {word}", text)
    return int(m[-1]) if m else 0


def parse_pytest(text: str) -> dict:
    t = strip_ansi(text)
    # isolate the pytest summary line (last line carrying a count keyword)
    summary = ""
    for line in reversed(t.splitlines()):
        if re.search(r"\d+ (passed|failed|error|skipped|deselected|xfailed|xpassed)", line):
            summary = line
            break
    if not summary:
        if "no tests ran" in t:
            return {"passed": 0, "failed": 0, "errors": 0, "skipped": 0,
                    "xfailed": 0, "xpassed": 0, "got": 0}
        summary = t
    passed = _n("passed", summary)
    failed = _n("failed", summary)
    errors = _n("error", summary)   # matches "error" and "errors"
    skipped = _n("skipped", summary)
    xfailed = _n("xfailed", summary)
    xpassed = _n("xpassed", summary)
    got = passed + failed + errors + skipped + xfailed + xpassed
    skip_reasons: list[tuple[int, str]] = []
    for line in t.splitlines():
        match = re.match(r"SKIPPED \[(\d+)\] .*?: (.+)$", line.strip())
        if match:
            skip_reasons.append((int(match.group(1)), match.group(2).strip()))
    return {"passed": passed, "failed": failed, "errors": errors,
            "skipped": skipped, "xfailed": xfailed, "xpassed": xpassed,
            "got": got, "skip_reasons": skip_reasons}


def coverage_verdict(c: dict, expected: Optional[int], passed: bool,
                     note: str) -> tuple[bool, str]:
    """Apply the executed-coverage rules shared by the pytest AND vitest paths.

    Both parsers report `got` as passed+failed+skipped, so both are vulnerable
    to the same lie, and only the pytest path was fixed the first time. One
    implementation, two call sites, so a future fix cannot land on one path and
    silently miss the other.

    Rule 1 -- a suite where EVERY test skipped asserted nothing, so it proves
    nothing. Reporting PASS there makes a green scoreboard mean "did not run",
    which is the one thing a merge gate must never say.

    Rule 2 -- `expected` is an EXECUTED-test floor, never a collected-test
    floor. A skipped or xfailed test proves no assertion, so counting it toward
    the floor lets a suite trade real coverage for skips or xfails and stay green.
    An xpassed test counts because its assertions ran and held.
    """
    executed = c["got"] - c.get("skipped", 0) - c.get("xfailed", 0)
    if passed and c["got"] and executed == 0:
        if c.get("xfailed", 0) > 0:
            return False, (note + " " if note else "") + \
                f"no executed test: {c.get('skipped', 0)} skipped, {c['xfailed']} xfailed"
        return False, (note + " " if note else "") + "ALL skipped: no coverage"
    if expected is not None and passed and executed < expected:
        return False, (note + " " if note else "") + \
            f"executed-count regression: expected >= {expected}, got {executed}"
    if expected is not None and passed and executed > expected:
        return True, (note + " " if note else "") + \
            f"(executed-count drift: expected {expected})"
    return passed, note


def parse_vitest(text: str) -> dict:
    t = strip_ansi(text)
    line = ""
    for ln in t.splitlines():
        s = ln.strip()
        if s.startswith("Tests ") and ("passed" in s or "failed" in s):
            line = s
    if not line:
        # fall back to any line with "N passed" near "Tests"
        line = t
    passed = _n("passed", line)
    failed = _n("failed", line)
    skipped = _n("skipped", line)
    got = passed + failed + skipped
    skipped_files: list[tuple[str, int]] = []
    for output_line in t.splitlines():
        # Every vitest test-file extension this repo actually uses, not just
        # .test.ts: web/ is almost entirely .test.js / .test.jsx, so the
        # ts-only pattern made a skip in ANY web test unnameable, and an
        # unnameable skip trips the "reported N but named 0" rule below on a
        # correctly-declared skip. The rule is right; the pattern was partial.
        # Alternation LONGEST-FIRST: with js before jsx, a .test.jsx path was
        # captured truncated to .test.js and could never match its allowlist
        # entry (found live on the F-3 cadedit suite).
        match = re.search(r"(\S+\.test\.(?:tsx|ts|jsx|js|mjs|cjs)).*?(\d+) skipped",
                          output_line)
        if match:
            skipped_files.append((match.group(1).replace("\\", "/"), int(match.group(2))))
    return {"passed": passed, "failed": failed, "skipped": skipped, "got": got,
            "skipped_files": skipped_files}


def parse_file_timings(suite: Suite, text: str) -> list[dict]:
    """Read reporter rows only; never infer a file's time from suite wall time."""
    totals: dict[str, float] = {}
    basis = ""
    duration_section = False
    number = r"([0-9]+(?:\.[0-9]+)?)"
    path_pattern = r"((?:[A-Za-z]:)?[^\s:]+\.(?:py|tsx|ts|jsx|js|mjs|cjs))"
    for raw in text.splitlines():
        if len(raw) > 16384:
            continue
        line = strip_ansi(raw).strip()
        if suite.kind == "pytest":
            if re.fullmatch(r"=+ slowest (?:\d+ )?durations =+", line):
                duration_section = True
                continue
            if line.startswith("="):
                duration_section = False
            if not duration_section:
                continue
            match = re.fullmatch(number + r"s\s+(?:setup|call|teardown)\s+"
                                 + path_pattern + r"(?:::[^\r\n]*)?", line)
            if not match:
                continue
            value, path = match.groups()
            seconds = float(value)
            basis = "pytest phase duration sum"
        elif suite.kind == "vitest":
            match = re.fullmatch(r"[✓✔×✘❯]\s+" + path_pattern
                                 + r"\s+\(\d+ tests?(?: \| \d+ (?:failed|skipped))*\)\s+"
                                 + number + r"\s*(ms|s|m)", line)
            if not match:
                continue
            path, value, unit = match.groups()
            seconds = float(value) * {"ms": 0.001, "s": 1, "m": 60}[unit]
            basis = "vitest reported file duration"
        elif suite.kind in ("playwright", "script"):
            # Some browser suites are script wrappers; the row itself must
            # still have the list reporter's bounded, numbered result shape.
            match = re.fullmatch(r"[✓✔✘×x]\s+\d+\s+(?:\[[^\]\r\n]+\]\s+›\s+)?"
                                 + path_pattern + r":\d+(?::\d+)?\s+›\s+[^\r\n]*?\s+\("
                                 + number + r"(ms|s|m)\)", line)
            if not match:
                continue
            path, value, unit = match.groups()
            seconds = float(value) * {"ms": 0.001, "s": 1, "m": 60}[unit]
            basis = "playwright test duration sum"
        else:
            continue
        # Only a file path reaches the durable sink, never the trailing nodeid
        # or title. Resolve symlinks as well as '..' before enforcing the root.
        if not re.fullmatch(r"[A-Za-z0-9_./\\:+@()-]+", path):
            continue
        path = path.replace("\\", "/")
        if PureWindowsPath(path).drive and os.name != "nt":
            continue
        try:
            relative = (suite.cwd / path).resolve().relative_to(REPO.resolve()).as_posix()
        except (OSError, ValueError, RuntimeError):
            continue
        if not math.isfinite(seconds):
            continue
        total = seconds if suite.kind == "vitest" else totals.get(relative, 0.0) + seconds
        if math.isfinite(total):
            totals[relative] = total
    return [{"file": path, "seconds": seconds, "basis": basis}
            for path, seconds in sorted(totals.items())]


_STUDIO_PANELS_SUITES = frozenset({
    "web-studio-panels-proof",
    "web-studio-panels-proof-2",
})
PW_PHASE_FILES = frozenset("web/e2e/" + name for name in (
    "campaign-panel.spec.mjs", "recovery-controls.spec.mjs",
    "workspace-create-no-prompt.spec.mjs", "viewer-grid-toggle.spec.mjs",
    "studio-ux-regressions.spec.mjs", "project-page-editor.spec.mjs"))
PW_PHASE_MAX_LINE = 4096
PW_PHASE_MAX_ROWS = 1000
PW_PHASE_BASIS = "playwright public test/step durations; gaps unattributed"
PW_PHASE_IDENTITIES = ("line", "column", "worker_index", "retry", "repeat_index")
PW_PHASE_DURATIONS = ("duration_ms", "setup_ms", "teardown_ms", "api_ms",
                      "reported_navigation_api_ms", "unattributed_ms")


def parse_pw_phases(suite: Suite, text: str) -> list[dict]:
    """Only bounded, public result-duration partitions reach durable stdout."""
    if suite.id not in _STUDIO_PANELS_SUITES:
        return []
    rows = []
    for raw in text.splitlines():
        if len(raw) > PW_PHASE_MAX_LINE or not raw.startswith("LEAF_PW_PHASE "):
            continue
        try:
            row = json.loads(raw[len("LEAF_PW_PHASE "):])
            if (not isinstance(row, dict)
                    or row.get("schema") != "leaf.ci.playwright-phase.v1"
                    or row.get("file") not in PW_PHASE_FILES
                    or row.get("basis") != PW_PHASE_BASIS
                    or row.get("status") not in ("passed", "failed", "timedOut", "skipped", "interrupted", "unknown")
                    or type(row.get("truncated")) is not bool):
                continue
            if any(type(row.get(key)) is not int or row[key] < 0 or not math.isfinite(row[key])
                   for key in PW_PHASE_IDENTITIES):
                continue
            if any(type(row.get(key)) not in (int, float) or row[key] < 0
                   or not math.isfinite(row[key]) for key in PW_PHASE_DURATIONS):
                continue
            if (abs(sum(row[key] for key in ("setup_ms", "teardown_ms", "api_ms", "unattributed_ms"))
                    - row["duration_ms"]) > 0.005
                    or row["reported_navigation_api_ms"] > row["api_ms"]):
                continue
            optional = {}
            if "api_lines" in row:
                lines = row["api_lines"]
                if not isinstance(lines, list) or len(lines) > 16:
                    continue
                sanitized = []
                seen = set()
                for item in lines:
                    if (not isinstance(item, dict)
                            or type(item.get("line")) is not int
                            or not 0 < item["line"] <= 9007199254740991
                            or item["line"] in seen
                            or type(item.get("api_ms")) not in (int, float)
                            or not math.isfinite(item["api_ms"])
                            or not 0 <= item["api_ms"] <= row["api_ms"] + 0.005):
                        break
                    seen.add(item["line"])
                    sanitized.append({"line": item["line"], "api_ms": item["api_ms"]})
                if len(sanitized) != len(lines):
                    continue
                optional["api_lines"] = sanitized
            if "api_lines_omitted" in row:
                omitted = row["api_lines_omitted"]
                if type(omitted) is not int or omitted < 0 or not math.isfinite(omitted):
                    continue
                optional["api_lines_omitted"] = omitted
            sanitized_row = {key: row[key] for key in (
                "schema", "file", *PW_PHASE_IDENTITIES, "status", *PW_PHASE_DURATIONS,
                "truncated", "basis")}
            rows.append({**sanitized_row, **optional})
            if len(rows) >= PW_PHASE_MAX_ROWS:
                break
        except (ValueError, TypeError, OverflowError, RecursionError):
            continue
    return rows


def emit_pw_phases(suite: Suite, text: str, attempt: int) -> None:
    try:
        for timing in parse_pw_phases(suite, text):
            row = {**timing, "suite_id": suite.id, "attempt": attempt}
            line = "LEAF_PW_PHASE " + json.dumps(row, separators=(",", ":"))
            if len(line) <= PW_PHASE_MAX_LINE:
                print(line, flush=True)
    except Exception:
        pass


def emit_file_timings(suite: Suite, text: str, attempt: int) -> None:
    # Telemetry, including parser or stdout failures, cannot change a verdict.
    try:
        for timing in parse_file_timings(suite, text):
            row = {"schema": "leaf.ci.file-timing.v1", "suite_id": suite.id,
                   "attempt": attempt, **timing}
            print("LEAF_FILE_TIMING " + json.dumps(row, separators=(",", ":")), flush=True)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# npm audit: registry-outage-tolerant classification (harness-audit-high)
# --------------------------------------------------------------------------- #
# The advisory-bulk endpoint (registry.npmjs.org/-/npm/v1/security/advisories/bulk)
# has real outages: 503 Service Unavailable, "npm error audit endpoint returned
# an error". That is NOT a lockfile finding, but before this fix the runner
# could not tell the difference: npm's OWN internal retry loop (default
# fetch-retries=2, fetch-timeout=300000ms) turned one outage into a ~700-840s
# shard, the runner's generic --retry re-ran the whole thing once more
# immediately into the same outage, and the suite reported a plain FAIL --
# measured 2026-09-04 on PR #989 (run 33840004101), PR #987 (run 33859010815,
# twice), and PR #1004 (run 33855837981), each ~15 minutes of runner time for
# a result that said nothing about the dependency tree.
#
# Fix: classify every attempt as PASS (exit 0) / FAIL (a JSON advisory report
# at/above the level) / UNAVAILABLE (registry or transport error, no usable
# JSON report) and retry ONLY the UNAVAILABLE case, bounded, entirely inside
# ONE run_suite() call so the outer --retry never re-enters the same outage.
# npm's own retry loop is disabled (--fetch-retries=0) and its per-attempt
# wait is capped (--fetch-timeout) so a single attempt cannot itself balloon;
# this runner does the backoff instead.
#
# Worst-case wall, named so a regression against it reads like a failing test.
# This MUST use the subprocess hard-kill (AUDIT_SUBPROCESS_TIMEOUT_S), never
# npm's own --fetch-timeout hint: --fetch-timeout bounds one HTTP request
# inside npm, not the child process, so it is not what actually stops a stuck
# attempt. A version of this constant computed from AUDIT_FETCH_TIMEOUT_S
# (140s) named a bound the code did not enforce (round-1 nit 1); this is the
# real one:
#   AUDIT_MAX_ATTEMPTS * AUDIT_SUBPROCESS_TIMEOUT_S + sum(AUDIT_BACKOFF_S)
#   =  3 * 90s                  + (20s + 60s)                = 350s
# against the ~1500s two attempts cost today (~4x headroom).
AUDIT_MAX_ATTEMPTS = 3
AUDIT_BACKOFF_S: tuple[int, ...] = (20, 60)   # sleep before internal attempt 2, 3
AUDIT_FETCH_TIMEOUT_S = 20                    # --fetch-timeout bound per attempt
# 45s measured too thin (round-1 nit 2): a healthy attempt through this runner
# took 22.8s, and the raw command 7.6s-15.0s; 45s left under 2x margin over a
# real, non-outage run under CI load, which would misclassify a merely SLOW
# registry as UNAVAILABLE. 90s keeps ~4x margin over the slowest healthy
# measurement while staying a small fraction of npm's own ~700-840s internal
# retry loop this fix exists to bound.
AUDIT_SUBPROCESS_TIMEOUT_S = 90                # hard safety net if npm ignores it
AUDIT_WORST_CASE_WALL_S = (AUDIT_MAX_ATTEMPTS * AUDIT_SUBPROCESS_TIMEOUT_S
                           + sum(AUDIT_BACKOFF_S))  # == 350
AUDIT_ADVISORY_ENDPOINT = "registry.npmjs.org/-/npm/v1/security/advisories/bulk"
# Operator, 2026-11-17 about 12:20 PM CT, relayed by orchestrator 61e6960b: 'yes approve the 14 day exception'. Approved scope: GHSA-fc5q-39xc-vjpf only, in harness-audit-high only, expires 2026-12-01 or when a patched picomatch publishes (whichever first); production high findings stay enforced.
# remove this entry when a patched picomatch publishes (bump the lock instead) or on expiry
AUDIT_ADVISORY_EXCEPTIONS = {
    "GHSA-fc5q-39xc-vjpf": {
        "expires": "2026-12-01",
        "reason": "picomatch ReDoS, no patched release; dev-only test toolchain",
        "approval": "operator 2026-11-17: 'yes approve the 14 day exception'",
    },
}
# Real reason phrases npm itself prints next to a 5xx transport failure. Used
# ONLY as a same-LINE co-occurrence check (see _audit_transport_signal) —
# never a whole-blob substring test — specifically so this can never fire on
# an unrelated 5xx-shaped number (an EJSONPARSE byte offset, a package version
# like 1.500.0) that happens to share a digit pattern with a real HTTP status.
_AUDIT_REASON_PHRASES: tuple[tuple[str, str], ...] = (
    ("Service Unavailable", "503"),
    ("Bad Gateway", "502"),
    ("Gateway Timeout", "504"),
    ("Internal Server Error", "500"),
)
_AUDIT_ERRNOS = ("ECONNRESET", "ETIMEDOUT", "ECONNREFUSED", "EAI_AGAIN", "ENOTFOUND")
_AUDIT_HTTP5XX = re.compile(r"\b5\d\d\b")


def _audit_transport_signal(combined: str) -> Optional[str]:
    """A REAL registry/transport signal, or None. Every branch below requires
    the number or errno to sit on the SAME LINE as its own marker — never a
    whole-blob regex search — because round 1 caught exactly that shape of
    bug: `_AUDIT_HTTP5XX.search(combined)` matched a bare 500-599 number
    ANYWHERE in npm's output, so an EJSONPARSE byte offset ("...at position
    512...") or a package version ("foo@1.500.0") reclassified a real,
    non-registry failure as a registry outage. The four signal shapes here are
    exactly the ones _classify_npm_audit's docstring promises and nothing
    more; an unrecognized failure still falls through to FAIL."""
    # (a) npm's own explicit "the audit endpoint itself errored" text — this
    # phrase is npm's, never emitted for any other condition, so it needs no
    # line-adjacency check of its own.
    if "audit endpoint returned an error" in combined:
        return "audit endpoint returned an error"
    for line in combined.splitlines():
        # (b1) an HTTP status on the SAME LINE as the advisories endpoint URL.
        if AUDIT_ADVISORY_ENDPOINT in line:
            m = _AUDIT_HTTP5XX.search(line)
            if m:
                return f"HTTP {m.group(0)}"
        # (b2) an "npm warn audit" / "npm error" line carrying a real HTTP
        # reason phrase — the digit on that SAME line if npm printed one,
        # else the phrase's own mapped code.
        if "npm warn audit" in line or "npm error" in line:
            for phrase, code in _AUDIT_REASON_PHRASES:
                if phrase in line:
                    m = _AUDIT_HTTP5XX.search(line)
                    return f"HTTP {m.group(0) if m else code}"
        # (c) a known errno, but ONLY on an npm error line — the same errno
        # text inside, say, a test's own assertion message must never count.
        if "npm error" in line:
            for errno in _AUDIT_ERRNOS:
                if errno in line:
                    return f"errno {errno}"
    return None


def _excepted_high_findings(report, lock, today,
                            exceptions=AUDIT_ADVISORY_EXCEPTIONS) -> tuple[bool, str]:
    """Except only known, unexpired high leaves on exclusively dev packages."""
    vulns = report.get("vulnerabilities")
    if not isinstance(vulns, dict):
        return False, "no vulnerabilities map"

    def leaves(name, visited):
        if name in visited:
            return set(), True
        finding = vulns.get(name)
        if not isinstance(finding, dict) or not isinstance(finding.get("via"), list):
            return set(), False
        visited = visited | {name}
        ids = set()
        for via in finding["via"]:
            if isinstance(via, str):
                child_ids, known = leaves(via, visited)
                if not known:
                    return set(), False
                ids.update(child_ids)
            elif isinstance(via, dict):
                if via.get("severity") not in ("high", "critical"):
                    continue
                url = via.get("url")
                if not isinstance(url, str):
                    return set(), False
                try:
                    parsed = urlparse(url)
                except ValueError:
                    return set(), False
                advisory = parsed.path.rsplit("/", 1)[-1]
                if (parsed.netloc != "github.com" or
                        not parsed.path.startswith("/advisories/") or
                        not advisory.startswith("GHSA-")):
                    return set(), False
                ids.add(advisory)
            else:
                return set(), False
        return ids, True

    packages = lock.get("packages") if isinstance(lock, dict) else None
    count, all_ids, expiries = 0, set(), []
    for name, finding in vulns.items():
        if not isinstance(finding, dict) or finding.get("severity") not in ("high", "critical"):
            continue
        ids, known = leaves(name, set())
        if not known or not ids:
            return False, f"{name}: no complete high/critical advisory leaves"
        for advisory in sorted(ids):
            exception = exceptions.get(advisory)
            try:
                expiry = date.fromisoformat(exception["expires"])
            except (TypeError, KeyError, ValueError):
                return False, f"{name}: {advisory} has no valid exception"
            if today >= expiry:
                return False, f"{name}: {advisory} exception expired"
            expiries.append(expiry)
        key = f"node_modules/{name}"
        if not isinstance(packages, dict) or key not in packages:
            return False, f"{name}: missing lockfile package"
        for path, package in packages.items():
            if path == key or path.endswith("/" + key):
                if not isinstance(package, dict) or package.get("dev") is not True:
                    return False, f"{name}: lockfile package is not dev-only"
        count += 1
        all_ids.update(ids)
    if not count:
        return False, "no high/critical findings"
    return True, (f"{count} high/critical finding(s) excepted: "
                  f"{sorted(all_ids)} until {min(expiries).isoformat()}")


def _classify_npm_audit(rc: int, stdout: str, stderr: str,
                        timed_out: bool, *, lock=None, today=None) -> tuple[str, str]:
    """Classify one npm-audit attempt. Never guesses: a real JSON advisory
    report wins on its own terms regardless of exit code text, and an
    unrecognized failure with no report and no transport signal FAILS closed
    rather than being swallowed as merely unavailable."""
    if rc == 0:
        return "PASS", ""
    report = None
    if stdout.strip():
        try:
            candidate = json.loads(stdout)
        except json.JSONDecodeError:
            candidate = None
        if isinstance(candidate, dict) and (
                "vulnerabilities" in candidate or "advisories" in candidate):
            report = candidate
    if report is not None:
        # metadata.vulnerabilities carries per-severity counts PLUS its own
        # "total" key (all severities, not just at/above --audit-level) --
        # summing every value would double-count total against itself. This
        # suite's argv hardcodes --audit-level=high (see its Suite(...)
        # registration), so the count that answers "did this cross the gate's
        # own threshold" is high+critical, not the all-severities total: a
        # report with only low/moderate findings that exits non-zero for some
        # OTHER reason must never read as if it broke a threshold it did not
        # reach (round-1 nit 5).
        vulns = report.get("metadata", {}).get("vulnerabilities", {})
        if isinstance(vulns, dict) and isinstance(vulns.get("total"), int):
            total = vulns["total"]
        elif isinstance(vulns, dict):
            total = sum(v for k, v in vulns.items()
                       if k != "total" and isinstance(v, int))
        else:
            total = None
        if isinstance(vulns, dict):
            at_or_above = sum(v for k, v in vulns.items()
                              if k in ("high", "critical") and isinstance(v, int))
        else:
            at_or_above = None
        if total is not None and at_or_above is not None:
            detail = (f"{at_or_above} advisories at/above high "
                      f"({total} total across all severities)")
        elif total is not None:
            detail = f"{total} advisories reported (all severities)"
        else:
            detail = "advisories reported"
        if lock is not None and today is not None:
            excepted, note = _excepted_high_findings(report, lock, today)
            if excepted:
                return "PASS", f"real advisory report: {detail}; EXCEPTED: {note}"
        return "FAIL", f"real advisory report: {detail}"
    combined = f"{stdout}\n{stderr}"
    if timed_out:
        return "UNAVAILABLE", (
            f"registry unavailable (no response within "
            f"{AUDIT_SUBPROCESS_TIMEOUT_S}s): {AUDIT_ADVISORY_ENDPOINT}")
    signal = _audit_transport_signal(combined)
    if signal is not None:
        return "UNAVAILABLE", f"registry unavailable ({signal}): {AUDIT_ADVISORY_ENDPOINT}"
    last = next((ln for ln in combined.strip().splitlines()[::-1] if ln.strip()), "")
    return "FAIL", f"unrecognized audit failure (exit {rc}, no JSON report): {last[:160]}"


def _cheap_lockfile_sha(cwd: Path) -> str:
    """Best-effort last commit that touched this suite's lockfile, purely to
    make the UNAVAILABLE note answer 'has the tree moved since the last green
    run' without a network call. Never raises, never blocks a real result on
    a git hiccup: any failure just reports 'unknown'."""
    lockfile = cwd / "package-lock.json"
    if not lockfile.exists():
        return "unknown"
    try:
        out = subprocess.run(
            ["git", "log", "-1", "--format=%H", "--", "package-lock.json"],
            cwd=str(cwd), capture_output=True, text=True, timeout=5,
            encoding="utf-8", errors="replace",
        )
        sha = out.stdout.strip()
        return sha if (out.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", sha)) \
            else "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def _lockfile_blob_sha(cwd: Path) -> str:
    """The git BLOB hash of cwd/package-lock.json at HEAD — the exact-bytes
    identity the lockfile-transitivity rule is built on (see verify_shard_
    results' UNAVAILABLE handling), distinct from _cheap_lockfile_sha's COMMIT
    hash above: two different commits (different trees) can carry the
    byte-identical lockfile, and it is exactly that case the transitivity rule
    exists to recognize — "same audit input, already proven clean, on some
    EARLIER tree" — so a commit hash would refuse a match a blob hash allows.
    Never raises, returns '' (never a placeholder string) on any failure, so a
    caller comparing shas never gets a false-equal from two unreadable results
    both defaulting to the same sentinel."""
    lockfile = cwd / "package-lock.json"
    if not lockfile.exists():
        return ""
    try:
        out = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "HEAD:./package-lock.json"],
            capture_output=True, text=True, timeout=5,
            encoding="utf-8", errors="replace",
        )
        sha = out.stdout.strip()
        return sha if (out.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", sha)) \
            else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _run_npm_audit_attempt(argv: List[str], cwd: Path, logf, attempt: int,
                           trace_env: Optional[dict] = None) -> tuple:
    """One bounded npm-audit subprocess call. Returns
    (rc, stdout, stderr, timed_out, spawn_err)."""
    spawn_command, use_shell, shell_executable = normalize_spawn_command(argv)
    logf.write(f"$ (cwd={cwd}) {' '.join(argv)}\n"
              f"$ internal attempt {attempt}/{AUDIT_MAX_ATTEMPTS} "
              f"@ {time.strftime('%Y-%m-%dT%H:%M:%S')}\n")
    logf.flush()
    timed_out = False
    spawn_err = ""
    try:
        proc = subprocess.run(
            spawn_command, cwd=str(cwd), env={**clean_env(), **(trace_env or {})},
            capture_output=True, text=True, timeout=AUDIT_SUBPROCESS_TIMEOUT_S,
            shell=use_shell, executable=shell_executable,
            encoding="utf-8", errors="replace",
        )
        stdout, stderr, rc = _text(proc.stdout), _text(proc.stderr), proc.returncode
    except subprocess.TimeoutExpired as exc:
        stdout = _text(exc.stdout)
        stderr = _text(exc.stderr) + \
            f"\n[TIMEOUT >{AUDIT_SUBPROCESS_TIMEOUT_S}s]"
        rc, timed_out = 124, True
    except OSError as exc:
        spawn_err = f"{type(exc).__name__}: {str(exc)[:160]}"
        stdout, stderr, rc = "", f"[SPAWN FAILURE] {spawn_err}", 127
    logf.write(stdout + "\n" + stderr + "\n\n")
    logf.flush()
    return rc, stdout, stderr, timed_out, spawn_err


def run_npm_audit_suite(suite: Suite, log_path: Path) -> Result:
    """kind == 'npm-audit': up to AUDIT_MAX_ATTEMPTS bounded attempts with
    backoff between UNAVAILABLE (registry outage) results, all inside this one
    call so the runner's generic --retry (immediate, no backoff) never
    re-enters the same outage. A real advisory report FAILS on the first
    attempt, exactly as before; only UNAVAILABLE is retried."""
    argv = [str(a) for a in suite.argv]
    t0 = time.perf_counter()
    status, note = "FAIL", "no attempt executed"
    try:
        lock = json.loads((suite.cwd / "package-lock.json").read_text(encoding="utf-8"))
    except Exception:
        lock = None
    # The operator's exception applies to this suite only.
    if suite.id != "harness-audit-high":
        lock = None
    with open(log_path, "w", encoding="utf-8", errors="replace") as logf:
        for i in range(1, AUDIT_MAX_ATTEMPTS + 1):
            rc, stdout, stderr, timed_out, spawn_err = _run_npm_audit_attempt(
                argv, suite.cwd, logf, i, trace_env=suite_trace_env(suite, log_path.parent, i))
            if spawn_err:
                status, note = "FAIL", f"spawn failure: {spawn_err}"
            else:
                status, note = _classify_npm_audit(
                    rc, stdout, stderr, timed_out, lock=lock, today=date.today())
            if status != "UNAVAILABLE":
                break
            if i < AUDIT_MAX_ATTEMPTS:
                backoff = AUDIT_BACKOFF_S[i - 1]
                logf.write(f"[UNAVAILABLE attempt {i}/{AUDIT_MAX_ATTEMPTS}: {note}; "
                          f"retrying in {backoff}s]\n\n")
                logf.flush()
                time.sleep(backoff)
        seconds = time.perf_counter() - t0
        if status == "UNAVAILABLE":
            sha = _cheap_lockfile_sha(suite.cwd)
            note = (f"{note} after {AUDIT_MAX_ATTEMPTS} attempts; "
                    f"NOT PROVEN BY AUDIT: registry unavailable, lockfile "
                    f"unchanged since {sha}")
        elif status == "PASS" and i > 1:
            note = (f"recovered from registry outage on attempt {i}/{AUDIT_MAX_ATTEMPTS}"
                    + (f"; {note}" if note else ""))
        logf.write((note or "(no note)") + "\n")
    return Result(suite, status,
                  {"PASS": "ok", "FAIL": "err", "UNAVAILABLE": "unavailable"}[status],
                  seconds, note=note, log_path=log_path, counts={})


# --------------------------------------------------------------------------- #
# runner
# --------------------------------------------------------------------------- #
QUEUED_BUDGET_S = 600.0
QUEUED_INITIAL_BACKOFF_S = 15.0
QUEUED_MAX_BACKOFF_S = 60.0


def reset_authored_tools(log_dir: Path) -> str:
    """Reset server/authored_tools.json to a clean {"tools": []}, backing up the
    prior content into the log dir first. Returns a human note."""
    backup = log_dir / "authored_tools.json.bak"
    if AUTHORED_TOOLS.exists():
        backup.write_bytes(AUTHORED_TOOLS.read_bytes())
        note = f"reset authored_tools.json (backup: {backup})"
    else:
        note = "authored_tools.json absent; wrote clean {\"tools\": []}"
    AUTHORED_TOOLS.write_text('{"tools": []}\n', encoding="utf-8")
    return note


def run_suite(suite: Suite, log_dir: Path, attempt: int = 1,
              reporting_disabled: bool = False,
              queued_budget_s: Optional[float] = None) -> Result:
    """Exit 75 reserves the same attempt slot, with its own bounded backoff."""
    if suite.read_audit_dir is not None:
        reason = read_audit_reason(suite)
        if reason:
            record_unaudited(suite, reason)
    budget = QUEUED_BUDGET_S if queued_budget_s is None else queued_budget_s
    started = time.perf_counter()
    backoff = QUEUED_INITIAL_BACKOFF_S
    seconds = queued_seconds = 0.0
    number = 0
    while True:
        number += 1
        physical_attempt = attempt + number - 1
        result = _run_suite_attempt(suite, log_dir, physical_attempt,
                                   reporting_disabled=reporting_disabled)
        if result.status in ("SKIP", "UNAVAILABLE"):
            record_unaudited(suite, result.note or "suite did not run")
        seconds += result.seconds
        if result.status != "QUEUED":
            break
        result.queued_seconds = queued_seconds
        record_attempt(result, log_dir, physical_attempt)
        remaining = budget - (time.perf_counter() - started)
        if remaining > 0:
            delay = min(backoff, remaining)
            with result.log_path.open("a", encoding="utf-8") as stream:
                stream.write(f"\n[QUEUED: {result.note}; retrying in {delay:g}s]\n")
            print(f"\nGATE_QUEUED id={suite.id} attempts={physical_attempt} "
                  f"seconds={queued_seconds:.1f} wait_seconds={delay:g}", flush=True)
            waiting = time.perf_counter()
            time.sleep(delay)
            queued_seconds += time.perf_counter() - waiting
            backoff = min(backoff * 2, QUEUED_MAX_BACKOFF_S)
        elapsed = time.perf_counter() - started
        if elapsed >= budget:
            result.status = "FAIL"
            result.got = "err"
            total_elapsed = QUEUED_BUDGET_S - budget + elapsed
            result.note = (f"{result.note} after {physical_attempt} attempts "
                           f"over {total_elapsed:.1f} s")
            result.queued_exhausted = True
            with result.log_path.open("a", encoding="utf-8") as stream:
                stream.write("\n" + result.note + "\n")
            print(f"\nGATE_QUEUED id={suite.id} attempts={physical_attempt} "
                  f"seconds={queued_seconds:.1f}", flush=True)
            break
    result.attempt_seconds = result.seconds
    result.seconds = seconds
    result.attempts = number
    result.queued_seconds = queued_seconds
    if number > 1 or result.queued_exhausted:
        result.queued_budget_used = time.perf_counter() - started
    return result


def _run_suite_attempt(suite: Suite, log_dir: Path, attempt: int = 1,
                       reporting_disabled: bool = False) -> Result:
    log_path = log_dir / (f"{suite.id}.log" if attempt == 1
                          else f"{suite.id}.retry{attempt - 1}.log")
    if suite.requires_linux and sys.platform != "linux":
        note = "linux-only service smoke: Linux required"
        log_path.write_text(note + "\n", encoding="utf-8")
        return Result(suite, "UNAVAILABLE", "unavailable", 0.0, note=note, log_path=log_path)

    # DB-gated suites: probe first, SKIP-with-reason when unreachable. On
    # REACHABLE, inject the resolved DSN as DATABASE_URL for the child: the
    # probe accepts a file-only DSN (platform/.env.local), and a suite that
    # skipif-gates on the env var must RUN in that case, not green-skip.
    # uses_database suites get the same probe and injection whenever the gate
    # supplies a database (LEAF_GATE_DATABASE_URL) or requires one; otherwise
    # they keep the ambient environment, so a DB-less checkout still runs
    # their offline half. Under LEAF_GATE_REQUIRE_DATABASE=1 an unreachable
    # database is a FAIL row for both kinds, never a SKIP: the run fails loudly
    # instead of reporting a green gate whose PostgreSQL proofs never ran.
    db_env: dict = {}
    if suite.db_deferred:
        return Result(suite, "SKIP", "skip", 0.0,
                      note=f"database proof deferred: {suite.db_deferred}", log_path=None,
                      skipped_by_gate="db_gated")
    wants_gate_db = suite.uses_database and (
        database_required() or os.environ.get("LEAF_GATE_DATABASE_URL", "").strip())
    if suite.db_gated or wants_gate_db:
        ok, msg, dsn = probe_platform_db()
        if not ok:
            if database_required():
                note = (f"PostgreSQL required (LEAF_GATE_REQUIRE_DATABASE=1) but "
                        f"unreachable ({msg})")
                record_unaudited(suite, note)
                with open(log_path, "w", encoding="utf-8", errors="replace") as logf:
                    logf.write(f"[DATABASE REQUIRED] {note}\n")
                return Result(suite, "FAIL", "err", 0.0, note=note, log_path=log_path)
            if suite.db_gated:
                return Result(suite, "SKIP", "skip", 0.0,
                              note=f"platform DB unreachable ({msg})", log_path=None,
                              skipped_by_gate="db_gated")
            # An explicit but unreachable LEAF_GATE_DATABASE_URL: run the suite
            # with that DSN anyway, so its PostgreSQL tests fail by name.
        if dsn:
            # A suite run_lanes() moved to a slot clone gets that clone's DSN;
            # its "postgres-<k>" lock keeps it the clone's only user.
            dsn = _PG_SLOT_BY_SUITE.get(suite.id, dsn)
            db_env["DATABASE_URL"] = dsn
            db_env.update(dict.fromkeys(suite.db_env_aliases, dsn))
    # A skip that only means "no database" is tolerated only when none was
    # handed to this child (see Suite.database_skip_reasons).
    allowed_skips = suite.allowed_skip_reasons + (
        () if db_env else suite.database_skip_reasons)

    # Opt-in suites: SKIP-with-reason unless their env flag is truthy.
    if suite.opt_in_env and os.environ.get(suite.opt_in_env, "").strip().lower() \
            not in ("1", "true", "yes", "on"):
        return Result(suite, "SKIP", "skip", 0.0,
                      note=f"opt-in: set {suite.opt_in_env}=1 (needs Docker)",
                      log_path=None, skipped_by_gate="opt_in_env")

    # npm-audit runs its OWN bounded, backed-off attempt loop (see
    # run_npm_audit_suite): a registry outage must never masquerade as a
    # lockfile finding, and it must never re-enter the same outage through the
    # generic --retry below. This bypasses the fault-injection drill and the
    # generic subprocess path entirely; a real advisory report still FAILS.
    if suite.kind == "npm-audit":
        return run_npm_audit_suite(suite, log_path)

    pre_note = ""
    if suite.reset_authored:
        pre_note = reset_authored_tools(log_dir)

    t0 = time.perf_counter()
    argv = [os.fsdecode(a) for a in suite.argv]
    if suite.id in ("gate-runner-selftest", "merge-queue-workflow") and suite.kind == "pytest":
        workers = _gate_selftest_workers()
        if workers > 1:
            # Most tests live in one module, so loadscope would put them on one worker.
            # Apply at launch so host CPU counts and the kill switch leave the catalog stable.
            argv += ["-n", str(workers), "--dist", "worksteal"]
    vitest_selection = {}
    if suite.id == _HARNESS_VITEST_ID and suite.kind == "vitest":
        argv = _with_vitest_max_workers(
            argv, resolve_harness_vitest_max_workers(_effective_cpus(), _effective_mem_bytes()))
    if suite.id in _WEB_VITEST_IDS and suite.kind == "vitest" and suite.cwd == WEB:
        argv = _apply_vitest_max_workers(
            argv, resolve_vitest_max_workers(_effective_cpus(), _effective_mem_bytes()))
        policy = load_vitest_related_selection()
        if os.environ.get("LEAF_CI_FULL") == "1" or policy is None:
            decision = {"base": None, "mode": "full",
                        "reason": "full_override" if os.environ.get("LEAF_CI_FULL") == "1"
                        else "helper_unavailable", "changed_count": 0, "reader_count": 0}
        else:
            decision = collect_vitest_selection_once(policy)
        if decision["mode"] == "related":
            try:
                argv = policy.related_argv(argv, decision["inputs"])
            except ValueError:
                decision.update(mode="full", reason="unsupported_launcher")
        vitest_selection = {k: v for k, v in decision.items() if k != "inputs"}
        print("LEAF_VITEST_SELECTION " + json.dumps(vitest_selection, sort_keys=True), flush=True)
    trace_env = {}
    report_failure = {}
    reporting_injected = False
    try:
        # Commit both only after report setup succeeds; partial injection must
        # not change the command or environment of the original suite.
        if reporting_disabled:
            report_failure = {
                "test_report_complete": False, "reporting_injected": False,
                "test_report_incomplete_reasons": ["reporter_startup_failure"],
            }
        else:
            reporting_env = suite_trace_env(suite, log_dir, attempt)
            reporting_argv = reporting_command(suite, list(argv), reporting_env)
            copy_failure = reporting_env.pop("LEAF_TEST_REPORT_INCOMPLETE_REASON", None)
            if copy_failure:
                report_failure = {
                    "test_report_complete": False, "reporting_injected": False,
                    "test_report_incomplete_reasons": [copy_failure],
                }
            else:
                reporting_injected = reporting_argv != argv
                argv, trace_env = reporting_argv, reporting_env
    except Exception as exc:
        report_failure = {
            "test_report_complete": False,
            "test_report_incomplete_reasons": [f"reporting_injection_failed:{type(exc).__name__}"],
        }
    if vitest_selection:
        # Set after reporter setup, which may replace trace_env. Clear any
        # inherited marker on full fallback as well as on the full override.
        trace_env["LEAF_VITEST_VERIFIED_RELATED"] = (
            "1" if vitest_selection["mode"] == "related" else "0")
    argv = read_audit_command(suite, argv, trace_env, attempt)
    if suite.kind == "pytest" and "pytest" in argv:
        if str(SCRIPTS_DIR / "ci/run_unprivileged_pytest.py") in argv:
            # The identity launcher has a fixed argv allowlist. Pytest's own
            # options environment passes through it without loading a plugin.
            trace_env["PYTEST_ADDOPTS"] = (os.environ.get("PYTEST_ADDOPTS", "")
                                           + " --durations=0 --durations-min=0")
        else:
            argv = argv + ["--durations=0", "--durations-min=0"]
    # Fault-injection drill: LEAF_GATE_FAULT_INJECT="<suite-id>:spawn" points
    # this suite's FIRST attempt at a nonexistent binary, exercising the real
    # spawn-failure path end to end (attempt 2+ runs the real argv, so the
    # drill proves a transient spawn failure survives as a retried PASS).
    fault = os.environ.get("LEAF_GATE_FAULT_INJECT", "")
    if fault and attempt == 1 and fault == f"{suite.id}:spawn":
        argv = [argv[0] + ".fault-injected-missing.exe"] + argv[1:]
    spawn_command, use_shell, shell_executable = normalize_spawn_command(argv)
    capture_output = None
    capture_evidence = {}
    timeout_s = suite.timeout_s
    try:
        captured = capture_spawn(suite, attempt, spawn_command, trace_env)
        if captured is not None:
            spawn_command, capture_output = captured
            use_shell, shell_executable = False, None
            timeout_s += PROCESS_CAPTURE_DECODE_BUDGET_S
    except Exception as exc:
        capture_evidence = {"process_capture_errors": [f"capture_setup_failed:{type(exc).__name__}"]}
    service_env = {}
    service_log = None
    if suite.id in _SERVICE_SMOKE_SUITES:
        import uuid
        service_dir = (log_dir / f"page-service-{uuid.uuid4().hex}").resolve()
        service_dir.mkdir(parents=True)
        service_log = service_dir / "server.log"
        service_env = {"LEAF_PAGE_SMOKE_DIR": str(service_dir),
                       "LEAF_PAGE_SMOKE_PYTHON": sys.executable}
    if suite.id == "web-staging-fixes-check":
        # check:staging-fixes runs check:bundle-budget -> npm run build; reuse the
        # cryptographically verified CI prerequisite web/dist when its receipt matches.
        service_env["LEAF_WEB_REUSE_CI_PREBUILT"] = "1"
    spawn_err = ""
    with open(log_path, "w", encoding="utf-8", errors="replace") as logf:
        logf.write(f"$ (cwd={suite.cwd})\n$ {' '.join(argv)}\n"
                   f"$ attempt {attempt} @ {time.strftime('%Y-%m-%dT%H:%M:%S')}\n\n")
        if vitest_selection:
            logf.write("LEAF_VITEST_SELECTION " + json.dumps(vitest_selection, sort_keys=True) + "\n")
        if report_failure:
            logf.write("WARNING: " + report_failure["test_report_incomplete_reasons"][0] + "\n")
        logf.flush()
        try:
            corpus_launcher = str(SCRIPTS_DIR / "ci/run_unprivileged_pytest.py") in argv
            spawn = run_capture_command if capture_output is not None or corpus_launcher else subprocess.run
            proc = run_browser_command(suite,
                lambda *args, **kwargs: run_memory_command(suite, attempt, spawn, *args, **kwargs),
                spawn_command,
                cwd=str(suite.cwd), env={**clean_env(), **db_env, **trace_env, **service_env,
                                        **browser_suite_env(suite)},
                capture_output=True, text=True, timeout=timeout_s,
                shell=use_shell, executable=shell_executable,
                # text=True without an explicit encoding decodes with the system
                # ANSI codepage (cp1252 here), and vitest/tsc emit UTF-8 box and
                # quote glyphs. A byte outside cp1252 killed the reader thread,
                # left proc.stdout as None, and crashed the whole runner mid-gate
                # — the acceptance instrument itself failing on output encoding.
                encoding="utf-8", errors="replace",
            )
            out = _text(proc.stdout) + "\n" + _text(proc.stderr)
            rc = proc.returncode
        except subprocess.TimeoutExpired as exc:
            out = (_text(exc.stdout) + "\n" + _text(exc.stderr)
                   + f"\n[TIMEOUT >{timeout_s}s]")
            rc = 124
        except OSError as exc:
            # Spawn failure (missing binary, AV/file lock, process pressure).
            # This used to escape the try, kill the runner mid-gate, and lose
            # the scoreboard; report it as a FAIL row so the normal retry
            # applies to it exactly like a red suite.
            spawn_err = f"{type(exc).__name__}: {str(exc)[:160]}"
            out = f"[SPAWN FAILURE] {spawn_err}"
            rc = 127
        if service_log is not None:
            try:
                with service_log.open("rb") as diagnostic:
                    diagnostic.seek(0, os.SEEK_END)
                    diagnostic.seek(max(0, diagnostic.tell() - 64000))
                    detail = diagnostic.read().decode("utf-8", errors="replace")
            except OSError as exc:
                detail = f"producer log unavailable: {type(exc).__name__}"
            out = scrub_evidence(out + "\nPAGE_SMOKE producer diagnostics\n" + detail)
        logf.write(out)
    if capture_output is not None:
        capture_evidence, rc = capture_attempt_evidence(capture_output, rc)
    seconds = time.perf_counter() - t0

    emit_file_timings(suite, out, attempt)
    emit_pw_phases(suite, out, attempt)

    if rc == 75:
        reason = next((line.split("QUEUED:", 1)[1].strip()
                       for line in out.splitlines() if "QUEUED:" in line), "")
        if not reason:
            reason = next((line.strip() for line in reversed(out.splitlines())
                           if line.strip()), "exit 75")
        return Result(suite, "QUEUED", "-", seconds,
                      note=f"queued: {scrub_evidence(reason)[:240]}", log_path=log_path,
                      process_capture=capture_evidence)

    if reporting_injected and rc != 0:
        # Playwright's list reporter uses the same passed/failed count words.
        counts = parse_pytest(out) if suite.kind == "pytest" else parse_vitest(out)
        if counts["got"] - counts.get("skipped", 0) == 0:
            report_failure = {
                "test_report_complete": False, "reporting_injected": True,
                "test_report_incomplete_reasons": ["reporter_startup_failure"],
            }

    # Rows with no test output get an explicit hint so a bare nonzero exit is
    # diagnosable from the scoreboard alone: a spawn failure names its OS
    # error; an empty-output kill (observed 2026-07-23: an external sweeper
    # Stop-Processing gate pythons, which Git Bash surfaces as exit 127) is
    # called out as such instead of masquerading as a silent red suite.
    fail_hint = ""
    if spawn_err:
        fail_hint = f"spawn failure: {spawn_err}"
    elif rc == 124 and f"[TIMEOUT >{timeout_s}s]" in out:
        fail_hint = f"[TIMEOUT >{timeout_s}s]"
    elif rc != 0 and not out.strip():
        fail_hint = f"no output (exit {rc}): child failed to start or was killed externally"

    if suite.kind == "pytest":
        c = parse_pytest(out)
        passed = rc == 0 and c["failed"] == 0 and c["errors"] == 0
        note = pre_note
        if c["failed"] or c["errors"]:
            # The real refusal goes first: a bare EXP/GOT pair on the
            # scoreboard reads as an equality check, but the floor is a
            # skip-adjusted minimum, not an equality, and a genuine test
            # failure must never be left for the numbers alone to explain.
            real_fail = f"suite FAILED: {c['failed']} failed, {c['errors']} errors"
            note = (real_fail + " " + note) if note else real_fail
        if fail_hint and not passed:
            note = (note + " " if note else "") + fail_hint
        if c["skipped"]:
            note = (note + " " if note else "") + f"{c['skipped']} skipped"
            reported = sum(count for count, _ in c["skip_reasons"])
            unexpected = [reason for _, reason in c["skip_reasons"]
                          if not any(re.fullmatch(pattern, reason)
                                     for pattern in allowed_skips)]
            if reported != c["skipped"]:
                passed = False
                note += (f"; skip details incomplete: pytest reported {c['skipped']} "
                         f"but named {reported}")
            elif unexpected:
                passed = False
                note += "; non-allowlisted skip: " + "; ".join(unexpected)
        passed, note = coverage_verdict(c, suite.expected, passed, note)
        # A FAIL row must never reach the scoreboard with an empty note: an
        # empty note leaves the reader to infer the reason from the EXP/GOT
        # columns, which is exactly the misreading this card exists to close.
        if not passed and not note:
            note = "suite FAILED"
        return Result(suite, "PASS" if passed else "FAIL", str(c["got"]), seconds,
                      note=note.strip(), log_path=log_path, counts=c, test_report=report_failure,
                      process_capture=capture_evidence)

    if suite.kind == "vitest":
        c = parse_vitest(out)
        passed = rc == 0 and c["failed"] == 0
        note = ""
        if c["failed"]:
            note = f"suite FAILED: {c['failed']} failed"
        if c.get("skipped"):
            note = (note + " " if note else "") + f"{c['skipped']} skipped"
            actual = dict(c["skipped_files"])
            allowed = {}
            for path, count in suite.allowed_vitest_skips:
                allowed.setdefault(path, set()).add(count)
            reported = sum(actual.values())
            unexpected = {path: count for path, count in actual.items()
                          if count not in allowed.get(path, set())}
            if reported != c["skipped"]:
                passed = False
                note += (f"; skip details incomplete: vitest reported {c['skipped']} "
                         f"but named {reported}")
            elif unexpected:
                passed = False
                note += f"; non-allowlisted vitest skip: {unexpected}"
        if fail_hint and not passed:
            note = (note + " " if note else "") + fail_hint
        # Same zero-coverage and executed-floor rules as pytest suites, through
        # the same helper: vitest's `got` counts skips too, so an all-skipped
        # run used to clear its floor here and report a vacuous PASS.
        related = vitest_selection.get("mode") == "related"
        empty = (related and passed and c["got"] == 0
                 and "No test files found, exiting with code 0" in strip_ansi(out)
                 and not re.search(r"(?i)(unhandled|error|failed)", strip_ansi(out)))
        if empty:
            vitest_selection["empty"] = True
            note = "empty related selection"
        else:
            passed, note = coverage_verdict(c, 1 if related else suite.expected, passed, note)
        if not passed and not note:
            note = "suite FAILED"
        return Result(suite, "PASS" if passed else "FAIL", str(c["got"]), seconds,
                      note=note.strip(), log_path=log_path, counts=c, test_report=report_failure,
                      vitest_selection=vitest_selection)

    if suite.kind == "script":
        # Optional scripts are skipped before spawn through opt_in_env. Once a
        # script is selected, an unavailable prerequisite is a failed gate.
        if rc == 3:
            last = next((ln for ln in out.strip().splitlines() if ln.strip()), "")
            return Result(suite, "FAIL", "err", seconds,
                          note=last[:120] or "required environment unavailable",
                          log_path=log_path, counts={}, test_report=report_failure)
        return Result(suite, "PASS" if rc == 0 else "FAIL",
                      "ok" if rc == 0 else "err", seconds,
                      note=("" if rc == 0 else (fail_hint or f"exit {rc}")),
                      log_path=log_path, counts={}, test_report=report_failure)

    # tsc: pass/fail on exit code only
    passed = rc == 0
    return Result(suite, "PASS" if passed else "FAIL",
                  "ok" if passed else "err", seconds,
                  note=("" if passed else (fail_hint or f"tsc exit {rc}")),
                  log_path=log_path, counts={}, test_report=report_failure)


def run_suite_guarded(suite: Suite, log_dir: Path, attempt: int,
                      reporting_disabled: bool = False,
                      queued_budget_s: Optional[float] = None) -> Result:
    """One suite must never take down the whole gate: any unexpected
    runner-side exception (parse bug, log-dir I/O, ...) becomes a FAIL row on
    the scoreboard instead of an uncaught crash that loses every remaining
    suite and the scoreboard itself."""
    try:
        return run_suite(suite, log_dir, attempt=attempt,
                         **({"reporting_disabled": True} if reporting_disabled else {}),
                         **({"queued_budget_s": queued_budget_s}
                            if queued_budget_s is not None else {}))
    except Exception as exc:  # noqa: BLE001 — the scoreboard is the contract
        return Result(suite, "FAIL", "err", 0.0,
                      note=f"runner error: {type(exc).__name__}: {str(exc)[:160]}")


# --------------------------------------------------------------------------- #
# catalog integrity
# --------------------------------------------------------------------------- #
def duplicate_suite_ids(suites: List[Suite]) -> List[str]:
    """Ids registered more than once, in first-registration order.

    The id is the runner's only handle on a suite: `--only` matches against it
    (select_suites), and each child's output goes to <log-dir>/<id>.log. So a
    second registration under a live id runs the same tests twice, answers to
    the same `--only`, and lets the second child's log overwrite the first.

    The two registrations can also carry different labels and different
    expected floors, and then the scoreboard prints two differently-named rows
    for one test file -- one flagged for executed-count drift against the stale
    floor, one clean against the current one -- with nothing saying which floor
    the gate actually stands on. That is not a verdict, so the runner refuses
    to produce one.

    Ordered by where each id was FIRST registered, so the printed list reads
    down the catalog in the same order as the file the reader has to go fix.
    Keying on the repeat instead would order by second occurrence: `alpha,
    beta, beta, alpha` would report beta before alpha.
    """
    first_seen: dict[str, int] = {}
    dupes: set[str] = set()
    for index, suite in enumerate(suites):
        if suite.id in first_seen:
            dupes.add(suite.id)
        else:
            first_seen[suite.id] = index
    return sorted(dupes, key=lambda sid: first_seen[sid])


# --------------------------------------------------------------------------- #
# --only selection
# --------------------------------------------------------------------------- #
NO_FILTER = "all suites (no --only filter)"


def select_suites(suites: List[Suite],
                  patterns: List[str]) -> tuple[List[Suite], List[str]]:
    """Union filter for `--only`: a suite is selected when its id contains ANY
    of the given substrings, in the runner's declared suite order.

    Returns (selected, dead_patterns). A pattern matching no suite is reported
    rather than absorbed. Both halves exist for the same reason: on 2026-07-25
    two sessions typed `--only a --only b`, argparse kept only `b`, and the run
    printed a perfectly truthful `1 PASS 0 FAIL 0 SKIP` for a set nobody asked
    for. Unioning fixes the flag; refusing to run on a dead substring stops a
    typo from re-opening the same gap one pattern at a time.
    """
    selected = [s for s in suites if any(p in s.id for p in patterns)]
    dead = [p for p in patterns if not any(p in s.id for s in suites)]
    return selected, dead


def describe_selection(patterns: List[str]) -> str:
    """The `--only` selection, rendered so the scoreboard can be read straight
    back against the command line that produced it."""
    if not patterns:
        return NO_FILTER
    flags = " ".join(f"--only {p}" for p in patterns)
    if len(patterns) == 1:
        return flags
    return f"{flags}  (union of {len(patterns)} substrings)"


def selected_shard_suites(suites: List[Suite], plan_path: str,
                          count: int, index: int) -> List[Suite]:
    """Validate a trusted plan against the already resolved original union.

    Timing predictions and partition algorithms belong to the standalone
    trusted helper. Here only the exact coverage and local assignment matter.
    """
    with open(plan_path, encoding="utf-8") as source:
        plan = json.load(source)
    if not isinstance(plan, dict) or plan.get("schema") != "leaf.ci.selected-shards.v1":
        raise ValueError("invalid selected shard schema")
    expected = [suite.id for suite in suites]

    def ids(value):
        return (isinstance(value, list)
                and all(isinstance(item, str) and item and "\0" not in item for item in value)
                and len(set(value)) == len(value))

    selected = plan.get("selected_ids")
    if not ids(selected) or selected != expected:
        raise ValueError("selected_ids differ from the original --only union")
    shards = plan.get("shards")
    if not isinstance(shards, list) or len(shards) != count or not all(ids(s) for s in shards):
        raise ValueError("invalid selected shard lists or count")
    flattened = [sid for shard in shards for sid in shard]
    if (not shards[0] or len(flattened) != len(expected)
            or len(set(flattened)) != len(flattened) or set(flattened) != set(expected)):
        raise ValueError("selected shards must cover the exact union once with nonempty shard 0")
    for shard in shards:
        if shard != [sid for sid in expected if sid in set(shard)]:
            raise ValueError("selected shard IDs are not in catalog order")
    if not ids(plan.get("shard_ids")) or plan["shard_ids"] != shards[index]:
        raise ValueError("selected shard_ids differ from shards[index]")
    for key, coordinate in (("shard_count", count), ("shard_index", index)):
        if key in plan and (type(plan[key]) is not int or plan[key] != coordinate):
            raise ValueError("incorrect selected shard coordinates")
    if plan.get("algorithm") not in ("lpt", "equal-count"):
        raise ValueError("invalid selected partition algorithm")
    local = set(shards[index])
    return [suite for suite in suites if suite.id in local]


PR_TIER_SCHEMA = "leaf.ci.pr-tier.v1"
PR_TIER_PREREQUISITES = ("web-build", "harness-tsc-build", "ci-full-run-manifest-certificates")

# These remain in the generated tier for main and conservative fallback. Only
# explicit PR events may defer them when every changed path is clearly scoped.
PR_TIER_DEFERRED_SCOPES = {
    "web-studio-panels-proof": (
        ("web/", "vendor/", "contract/"),
        ("web/package.json", "web/package-lock.json", "web/playwright.config.mjs")),
    "web-studio-panels-proof-2": (
        ("web/", "vendor/", "contract/"),
        ("web/package.json", "web/package-lock.json", "web/playwright.config.mjs")),
    # 100% mocked via page.route('**/api/**', ...) in e2e/local/version-restore.spec.mjs.
    "web-version-restore-proof": (
        ("web/", "vendor/", "contract/"),
        ("web/package.json", "web/package-lock.json", "web/playwright.config.mjs")),
    # 100% mocked via page.route('http://leaf-proof.invalid/api/**', ...) in e2e/author-quota-gate.spec.mjs.
    "web-author-quota-gate": (
        ("web/", "vendor/", "contract/"),
        ("web/package.json", "web/package-lock.json", "web/playwright.config.mjs")),
    # Same page.route('**/api/**', ...) mock through e2e/local/version-restore-helpers.mjs as its sibling.
    "web-version-restore-proof-2": (
        ("web/", "vendor/", "contract/"),
        ("web/package.json", "web/package-lock.json", "web/playwright.config.mjs")),
    "studio-walk-regressions": (
        ("web/", "server/", "platform/", "harness/", "vendor/", "engine/",
         "executor/", "dispatch/", "contract/", "data/", "auth0/", "deploy/",
         "device-agent/", "da/"), ()),
    "harness-vitest": (
        ("harness/", "contract/", "vendor/", "engine/", "executor/", "web/",
         "server/", "platform/"), ()),
    "server-lab-runs": (
        ("server/", "platform/", "contract/", "executor/", "engine/", "data/"), ()),
    # Python chain only (scripts/solar_w1_* -> server/solar_*; data/rooftop_demo*,
    # docs/parity replay). No web/ or harness/ reads. Its main-broke trigger
    # (#3332) touched server/ only. scripts/ diffs fall outside PR_TIER_SCOPED_ROOTS
    # and keep every deferred suite.
    "scripts-solar-w1-studio-autofill-solve": (
        ("server/", "platform/", "contract/", "vendor/", "engine/", "executor/",
         "dispatch/", "data/", "auth0/", "deploy/", "device-agent/", "da/",
         "docs/parity/"), ()),
    # Full-stack OAuth flow (start-leaf.py: broker, app, harness, web); same
    # code roots as the full-stack studio-walk-regressions above.
    "web-link-service-flow": (
        ("web/", "server/", "platform/", "harness/", "vendor/", "engine/",
         "executor/", "dispatch/", "contract/", "data/", "auth0/", "deploy/",
         "device-agent/", "da/"), ()),
}
PR_TIER_SCOPED_ROOTS = frozenset({
    "web", "server", "platform", "harness", "vendor", "engine", "executor",
    "dispatch", "contract", "data", "auth0", "deploy", "device-agent", "da",
    "docs", "tools", "tests", "plans", "research", "tasks",
})


def pr_tier_changed_scoped(changed) -> bool:
    """True only for a nonempty diff of canonical paths under scoped roots."""
    if not isinstance(changed, (list, tuple, set, frozenset)) or not changed:
        return False
    for path in changed:
        if not isinstance(path, str):
            return False
        parts = path.split("/")
        if (not path or "\\" in path or ":" in path
                or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in path)
                or any(not part or part.startswith(".") for part in parts)
                or len(parts) < 2 or parts[0] not in PR_TIER_SCOPED_ROOTS):
            return False
    return True


pr_tier_changes_scoped = pr_tier_changed_scoped


def pr_tier_scope_matches(patterns, path: str) -> bool:
    """Gitignore-style: the last matching pattern wins; "!pattern" excludes."""
    matched = False
    for pattern in patterns:
        if pattern.startswith("!"):
            if matched and pr_tier_path_rule_matches(pattern[1:], path):
                matched = False
        elif not matched and pr_tier_path_rule_matches(pattern, path):
            matched = True
    return matched


def pr_tier_deferred_required(rows, changed, scopes=None, path_rules=None):
    """Fail closed on shared or ambiguous paths; direct ownership is additive.

    A tier ``pr_scopes`` entry supersedes the built-in PR_TIER_DEFERRED_SCOPES
    entry for the same suite; a suite with neither is not deferred.
    """
    scopes = scopes or {}
    path_rules = path_rules or {}
    deferred = set(PR_TIER_DEFERRED_SCOPES) | set(scopes)
    if not pr_tier_changed_scoped(changed):
        return deferred
    required = set()
    for row in rows:
        sid = row["id"]
        if sid in scopes:
            rules = path_rules.get(sid, ())
            if any(pr_tier_scope_matches(scopes[sid], path) or pr_tier_owns(row, path)
                   or any(pr_tier_path_rule_matches(rule, path) for rule in rules)
                   for path in changed):
                required.add(sid)
            continue
        if sid not in PR_TIER_DEFERRED_SCOPES:
            continue
        prefixes, files = PR_TIER_DEFERRED_SCOPES[sid]
        if any(path.startswith(prefixes) or path in files or pr_tier_owns(row, path)
               for path in changed):
            required.add(sid)
    return required


# Read-record family deferral (PR events only). A tier member whose ONLY
# reasons are proposal, fail30 history or unknown command ownership may skip a
# PR when the repository's traced read record shows it reads none of the
# top-level roots the PR changes. Hard-harm sentinels, contract keeps, main
# breaks, studio keeps and prerequisites never defer. Main pushes and every
# full run keep the whole tier. The records come from TRUSTED_SHA so a
# candidate cannot edit the evidence that skips its own suites, and any path
# in the record's run_all list (requirements, the runner, CI config) or any unscoped
# path keeps every such suite. LEAF_PR_FAMILY_FILTER=0 turns this off.
PR_TIER_SUITE_READS = ".codebuild/suite-reads.json"


def load_pr_tier_suite_reads():
    """{suite id: frozenset(top-level roots read)} plus the record's run_all globs.

    run_all lists paths the record never attributes to one suite (requirements,
    the runner, CI config); a change to any of them keeps every suite.
    """
    trusted_sha = os.environ.get("TRUSTED_SHA")
    if trusted_sha is not None:
        if not re.fullmatch(r"[0-9a-fA-F]{40}", trusted_sha):
            raise ValueError("invalid trusted source identity")
        raw = subprocess.run(
            ["git", "--no-replace-objects", "show", trusted_sha + ":" + PR_TIER_SUITE_READS],
            cwd=REPO, capture_output=True, text=True, encoding="utf-8", check=True, timeout=30).stdout
    else:
        raw = (REPO / PR_TIER_SUITE_READS).read_text(encoding="utf-8")
    data = json.loads(raw)
    if (not isinstance(data, dict) or data.get("version") != 1
            or not isinstance(data.get("suites"), dict)
            or not isinstance(data.get("run_all"), list) or not data["run_all"]
            or any(not isinstance(p, str) or not p for p in data["run_all"])):
        raise ValueError("invalid suite read record")
    records = {}
    for sid, entry in data["suites"].items():
        paths = []
        try:
            for key in ("files", "dirs", "exists", "globs"):
                paths.extend(entry[key])
            for child in entry["children"]:
                paths.extend(child["reads"])
        except (KeyError, TypeError):
            continue  # Unusable record: this suite simply stays in the tier.
        roots = set()
        for path in paths:
            if not isinstance(path, str) or not path:
                roots.add("*")
            elif path != ".":
                head = path.split("/", 1)[0]
                roots.add("*" if any(c in head for c in "*?[") else head)
        records[sid] = frozenset(roots)
    return records, tuple(data["run_all"])


def pr_tier_read_deferrable(tier: dict, ids, records) -> set:
    """Tier members whose every reason is deferrable and whose record is exact."""
    reasons = tier.get("reasons") if isinstance(tier.get("reasons"), dict) else {}
    out = set()
    for sid in set(tier["suite_ids"]) & set(ids):
        values = reasons.get(sid)
        if (sid not in PR_TIER_DEFERRED_SCOPES and sid not in PR_TIER_PREREQUISITES
                and sid in records and "*" not in records[sid]
                and isinstance(values, list) and values
                and all(isinstance(v, str) and (v in ("proposal", "unknown-ownership")
                                                or v.startswith("fail30:"))
                        for v in values)):
            out.add(sid)
    return out


def pr_tier_read_deferred_required(deferrable, records, run_all, changed) -> set:
    """Fail closed exactly like pr_tier_deferred_required, then match roots."""
    if not pr_tier_changes_scoped(changed):
        return set(deferrable)
    if any(pr_tier_path_rule_matches(pattern, path) or fnmatch.fnmatchcase(path, pattern)
           for pattern in run_all for path in changed):
        return set(deferrable)
    touched = {path.split("/", 1)[0] for path in changed}
    return {sid for sid in deferrable if records[sid] & touched}


def pr_tier_path(value: str) -> str:
    """Unify historical web test names without conflating server/harness paths."""
    value = value.replace("\\", "/").split("::", 1)[0]
    while value.startswith("./"):
        value = value[2:]
    if value.startswith("src/"):
        value = "web/" + value
    elif "/" not in value and (value.endswith((".js", ".jsx")) or "." not in value):
        value = "web/src/" + value
    if value.startswith("web/src/"):
        value = re.sub(r"\.(?:jsx|js)$", "", value)
    return value.rstrip("/")


def pr_tier_owned_paths(row: dict) -> List[str]:
    """Declared file/directory targets; npm scripts without targets stay unknown."""
    # This npm script runs one mocked browser spec; its runtime dependency
    # scope is conservatively widened by select_pr_tier below.
    if row.get("id") == "web-async-author-stage":
        return ["web/e2e/async-author-stage.spec.mjs"]
    paths = []
    for arg in row["command"][1:]:
        target = arg.split("::", 1)[0].replace("\\", "/")
        if target.startswith("-") or "=" in target:
            continue
        if not (re.search(r"\.(?:py|[cm]?js|jsx|tsx?)$", target)
                or target.rstrip("/").endswith(("/tests", "/test"))
                or target in ("tests", "test")):
            continue
        if target.startswith("<REPO>/"):
            target = target[len("<REPO>/"):]
        elif row["cwd"] not in (".", ".."):
            target = posixpath.normpath(row["cwd"].rstrip("/") + "/" + target)
        else:
            target = posixpath.normpath(target)
        paths.append(pr_tier_path(target))
    return paths


def pr_tier_path_rule_matches(pattern: str, path: str) -> bool:
    """Match a repo-relative path against an exact path, prefix/, or glob pattern."""
    if not isinstance(pattern, str) or not pattern or not isinstance(path, str) or not path:
        return False
    norm_path = path.replace("\\", "/")
    while norm_path.startswith("./"):
        norm_path = norm_path[2:]
    if pattern.endswith("/"):
        return norm_path.startswith(pattern)
    if pattern.endswith("/**"):
        prefix = pattern[:-3]
        return norm_path == prefix or norm_path.startswith(prefix + "/")
    if "/**/" in pattern:
        head, tail = pattern.split("/**/", 1)
        if fnmatch.fnmatchcase(norm_path, head + "/" + tail):
            return True
    return fnmatch.fnmatchcase(norm_path, pattern)


def pr_tier_owns(row: dict, path: str) -> bool:
    identity = pr_tier_path(path)
    # Older device logs omit the harness cwd from its test/ paths.
    identities = {identity}
    if identity.startswith("test/"):
        identities.add("harness/" + identity)
    for target in pr_tier_owned_paths(row):
        if any(p == target or p.startswith(target + "/") for p in identities):
            return True
    # Vitest's shard membership is determined at collection, so all shards own
    # the directory. Never guess one shard from an incomplete history.
    if row["kind"] == "vitest":
        return any(p.startswith(row["cwd"].rstrip("/") + "/") for p in identities)
    return False


def pr_tier_closure(selected, catalog_ids, dependencies=None):
    selected = set(selected) & set(catalog_ids)
    selected.update(set(PR_TIER_PREREQUISITES) & set(catalog_ids))
    dependencies = dependencies or {}
    while True:
        expanded = selected | {dep for sid in selected for dep in dependencies.get(sid, [])}
        if not expanded <= set(catalog_ids):
            raise ValueError("prerequisite absent from catalog")
        if expanded == selected:
            return selected
        selected = expanded


def load_pr_tier(path: str, *, quiet: bool = False):
    """An unusable or disabled policy preserves the pre-tier execution path."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or data.get("schema") != PR_TIER_SCHEMA
                or type(data.get("enabled")) is not bool):
            raise ValueError("invalid schema or enabled flag")
        if not data["enabled"]:
            if not quiet:
                print("INFO: PR tier disabled; using existing gate selection")
            return None
        for key in ("suite_ids", "catalog_suite_ids"):
            values = data.get(key)
            if (not isinstance(values, list) or not values
                    or any(not isinstance(v, str) or not v for v in values)
                    or len(values) != len(set(values))):
                raise ValueError("invalid " + key)
        if not set(data["suite_ids"]) <= set(data["catalog_suite_ids"]):
            raise ValueError("tier IDs outside recorded catalog")
        dependencies = data.get("prerequisites", {})
        if (not isinstance(dependencies, dict)
                or any(not isinstance(k, str) or not isinstance(v, list)
                       or any(not isinstance(d, str) or not d for d in v)
                       for k, v in dependencies.items())):
            raise ValueError("invalid prerequisites")
        path_rules = data.get("path_rules", {})
        if (not isinstance(path_rules, dict)
                or not set(path_rules) <= set(data["catalog_suite_ids"])
                or any(not isinstance(k, str) or not isinstance(v, list) or not v
                       or any(not isinstance(p, str) or not p or p.startswith("/")
                              or "\\" in p or ".." in p.split("/") for p in v)
                       for k, v in path_rules.items())):
            raise ValueError("invalid path_rules")
        scopes = data.get("pr_scopes", {})
        if (not isinstance(scopes, dict)
                or not set(scopes) <= set(data["catalog_suite_ids"])
                or any(not isinstance(v, list) or not v
                       or not any(isinstance(p, str) and not p.startswith("!") for p in v)
                       or any(not isinstance(p, str) or not p.lstrip("!") or p.startswith("!!")
                              or p.lstrip("!").startswith("/") or "\\" in p
                              or ".." in p.lstrip("!").split("/") for p in v)
                       for v in scopes.values())):
            raise ValueError("invalid pr_scopes")
        return data
    except (OSError, ValueError, UnicodeError) as exc:
        if not quiet:
            print(f"INFO: PR tier unavailable ({exc}); using existing gate selection")
        return None


def pr_tier_base() -> str:
    """Resolve the diff base; main must have a distinct, judged ancestor."""
    if os.environ.get("CODEBUILD_WEBHOOK_EVENT") == "PUSH":
        if os.environ.get("CODEBUILD_WEBHOOK_HEAD_REF") != "refs/heads/main":
            raise ValueError("tier requires a main push")
        head = os.environ.get("CODEBUILD_RESOLVED_SOURCE_VERSION", "")
        base = os.environ.get("LEAF_CI_LAST_JUDGED_SHA", "")
        if (not re.fullmatch(r"[0-9a-fA-F]{40}", head)
                or not re.fullmatch(r"[0-9a-fA-F]{40}", base)):
            raise ValueError("main tier requires exact head and judged baseline")

        def git(*args):
            proc = subprocess.run(["git", "--no-replace-objects", *args], cwd=REPO,
                                  capture_output=True, text=True, timeout=30)
            if proc.returncode:
                raise ValueError("main tier baseline unavailable or not an ancestor")
            return proc.stdout.strip()

        actual_head = git("rev-parse", "--verify", "HEAD^{commit}")
        if actual_head != head.lower():
            raise ValueError("main tier head mismatch")
        resolved_base = git("rev-parse", "--verify", base + "^{commit}")
        if resolved_base != base.lower() or resolved_base == actual_head:
            raise ValueError("main tier requires a distinct judged commit")
        git("merge-base", "--is-ancestor", resolved_base, actual_head)
        return resolved_base
    base = os.environ.get("TRUSTED_SHA") or os.environ.get("CODEBUILD_WEBHOOK_BASE_REF", "origin/main")
    if base.startswith("refs/heads/"):
        base = "refs/remotes/origin/" + base[len("refs/heads/"):]
    return base


def pr_tier_changed_paths() -> List[str]:
    """Diff main from its judged baseline, or a PR from its existing base."""
    base = pr_tier_base()
    raw = (None if os.environ.get("CODEBUILD_WEBHOOK_EVENT") == "PUSH"
           else os.environ.get("LEAF_CHANGED_PATHS"))
    if raw is not None:
        paths = json.loads(raw)
        if not isinstance(paths, list) or any(not isinstance(p, str) or not p for p in paths):
            raise ValueError("LEAF_CHANGED_PATHS must be a JSON list of paths")
        return paths
    proc = subprocess.run(
        ["git", "--no-replace-objects", "diff", "--no-renames", "--name-only", "-z", base + "...HEAD", "--"],
        cwd=REPO, capture_output=True, text=True, timeout=30)
    if proc.returncode:
        raise ValueError("PR changed paths unavailable")
    return [p for p in proc.stdout.split("\0") if p]


def pr_tier_outside_web_closure(changed) -> bool:
    """Only clearly scoped non-web paths can justify bounding historical work."""
    if not isinstance(changed, list) or not changed:
        return False
    for path in changed:
        if (not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9_./-]+", path)
                or any(part in ("", ".", "..") or part.startswith(".")
                       for part in path.split("/"))):
            return False
        parts = path.split("/")
        if len(parts) > 1 and parts[0] in ("server", "platform", "docs"):
            continue
        if len(parts) == 1 and path.lower().endswith(".md"):
            continue
        return False
    return True


def pr_tier_web_catchers(suite: Suite, tier: dict) -> Suite:
    """Resolve normalized fail30 identities exactly; never guess shard ownership."""
    if (suite.id not in _WEB_VITEST_IDS
            or suite.id not in tier["suite_ids"] or suite.kind != "vitest"
            or suite.cwd != WEB):
        return suite
    reasons = tier.get("reasons")
    reasons = reasons.get(suite.id) if isinstance(reasons, dict) else None
    if (not isinstance(reasons, list) or not reasons
            or any(not isinstance(reason, str) or not reason for reason in reasons)):
        return suite
    identities = [reason[len("fail30:"):] for reason in reasons if reason.startswith("fail30:")]
    if not identities:
        return suite
    paths = set()
    try:
        source = WEB.resolve() / "src"
        if not source.is_relative_to(REPO.resolve()):
            return suite
        for identity in identities:
            if (not re.fullmatch(r"web/src/(?:[A-Za-z0-9_-][A-Za-z0-9_.-]*/)*"
                                 r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.test", identity)
                    or any(part in (".", "..") for part in identity.split("/"))):
                return suite
            matches = [REPO / (identity + suffix) for suffix in (".js", ".jsx")
                       if (REPO / (identity + suffix)).is_file()]
            if len(matches) != 1:
                return suite
            target = matches[0]
            if not target.resolve().is_relative_to(source):
                return suite
            paths.add(target.relative_to(WEB).as_posix())
    except (OSError, ValueError, RuntimeError):
        return suite
    # Keep worker/shard/exclude flags, floors, skip policy and reporters intact.
    # The catalog fingerprint was computed from the original declarations.
    return replace(suite, argv=[*suite.argv, *sorted(paths)])


def web_family_rows(suites):
    return [{"id": s.id, "command": _fingerprint_argv(s.argv, cwd=s.cwd),
             "cwd": _fingerprint_cwd(s.cwd), "kind": s.kind} for s in suites]


def load_web_family_decision():
    # Lazy path import: a copied trusted runner must support --list without
    # importing checkout code, or requiring the helper alongside the copy.
    import importlib.util
    trusted_sha = os.environ.get("TRUSTED_SHA")
    if trusted_sha is not None:
        if not re.fullmatch(r"[0-9a-fA-F]{40}", trusted_sha):
            raise ValueError("invalid trusted source identity")
        # The CI loader exports the exact base SHA. A candidate helper must not
        # rewrite the policy deciding which candidate suites may be omitted.
        source = subprocess.run(
            ["git", "--no-replace-objects", "show",
             trusted_sha + ":scripts/ci/web_family.py"], cwd=REPO,
            capture_output=True, text=True, check=True, timeout=30).stdout
        namespace = {"__name__": "_leaf_trusted_web_family"}
        exec(compile(source, "<trusted-web-family>", "exec"), namespace)
        return namespace["web_family_decision"]
    spec = importlib.util.spec_from_file_location(
        "_leaf_web_family", SCRIPTS_DIR / "ci" / "web_family.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.web_family_decision


def selected_web_family_required(suites):
    # Only select_pr_tier can supply this proof. An ambient skip flag and an
    # arbitrary --only/full shard with no web rows are not unchanged-family proof.
    return not (suites and all(getattr(s, "web_family_safe_exclusion", False) for s in suites)
                and not any(row["cwd"] == "web" or row["id"] in
                            {"studio-walk-regressions", "web-demo-gate"}
                            for row in web_family_rows(suites)))


# --------------------------------------------------------------------------- #
# Shard setup needs (Wave 6): a native CI shard skips ephemeral PostgreSQL or
# the Chromium install only when NO planned suite can use it. Every predicate
# below fails closed: an unresolvable suite counts as needing the setup.
#
# PostgreSQL is exact: run_suite hands the gate DSN to db_gated/uses_database
# suites only, migrate_gate_database and the slot pool key on the same pair,
# and clean_env strips LEAF_GATE_DATABASE_URL from every other child.
#
# Chromium is a lexical over-approximation: any suite outside pytest, vitest
# and tsc (scripts and wrappers may launch a browser), any isolated browser
# proof, any suite whose id, label or argv names a browser surface, any pytest
# suite whose target files (or a conftest above them) reach a module naming
# playwright through import-by-stem mentions, and any vitest suite whose spec
# tree names a browser launcher. A missing browser fails a launch loudly; the
# predicate exists so that never happens on a planned suite.
_SETUP_SKIP_KINDS = frozenset({"pytest", "vitest", "tsc"})
_BROWSER_HINT = re.compile(
    r"playwright|chromium|chrome|browser|puppeteer|e2e|proof|walk|demo-gate|quota-gate|"
    r"author-stage|link-service|smoke|headless|screenshot|pdf|xbench|film", re.I)
_JS_BROWSER_LAUNCH = re.compile(
    r"""['"`](?:@playwright/test|playwright(?:-core)?|puppeteer(?:-core)?)['"`]|"""
    r"""chromium\.launch|launchPersistentContext|ms-playwright""")
_SCAN_PRUNE = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv",
                         "site-packages", "dist", "build", ".next", ".pytest_cache",
                         ".mypy_cache", "coverage", "test-results", "playwright-report"})
_SCAN_MAX_FILES = 40_000           # bounded walk; beyond it every suite needs setup
_SCAN_MAX_BYTES = 2 * 1024 * 1024  # a larger file is read as needing setup
_PY_PYTEST_CONFIGS = ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", "conftest.py")
_setup_scan_cache: dict = {}


def _scan_texts(root: Path, suffixes: tuple) -> Optional[dict]:
    """Every file under root with one of suffixes -> text; None when unbounded."""
    key = (str(root), suffixes)
    if key in _setup_scan_cache:
        return _setup_scan_cache[key]
    texts: Optional[dict] = {}
    count = 0
    for directory, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SCAN_PRUNE)
        for name in filenames:
            if not name.endswith(suffixes):
                continue
            count += 1
            path = Path(directory) / name
            try:
                if count > _SCAN_MAX_FILES or path.stat().st_size > _SCAN_MAX_BYTES:
                    raise OSError("scan bound")
                texts[path] = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                texts = None
                break
        if texts is None:
            break
    _setup_scan_cache[key] = texts
    return texts


# A Python file launches a browser only through the playwright package or a
# process argv naming it; it reaches one only by importing, loading or running
# another file by module name. Mentions in prose or assertions are not edges.
_PY_BROWSER_SEED = re.compile(
    r"^[ \t]*(?:from[ \t]+playwright\b|import[ \t]+playwright\b)|\b(?:sync|async)_playwright\b|"
    r"""['"]playwright['"][ \t]*[,\]\)]|chromium\.launch""", re.M)
_PY_IMPORT = re.compile(r"^[ \t]*import[ \t]+([\w. \t,]+)", re.M)
_PY_FROM = re.compile(r"^[ \t]*from[ \t]+(\.*)([\w.]*)[ \t]+import[ \t]+(\([^)]*\)|[^\n#]*)", re.M)
_PY_DYNAMIC = re.compile(r"""import_module\(\s*['"]([\w.]+)['"]""")
_PY_PATH_LITERAL = re.compile(r"""['"]([\w./-]*\.py)['"]""")


def _py_module_files(base_str: str, dotted: str, index: dict) -> list:
    rel = dotted.replace(".", os.sep)
    p1 = index.get(f"{base_str}{os.sep}{rel}.py")
    p2 = index.get(f"{base_str}{os.sep}{rel}{os.sep}__init__.py")
    if p1 is not None and p2 is not None:
        return [p1, p2]
    if p1 is not None:
        return [p1]
    if p2 is not None:
        return [p2]
    return []


def _py_edges(path: Path, text: str, index: dict, by_name: dict) -> set:
    """Files `path` can import, load or run, resolved against its ancestor
    directories (every one a possible sys.path root: an over-approximation)."""
    parents = path.parents
    roots_str = [str(path.parent)]
    for parent in path.parent.parents:
        if REPO == parent or REPO in parent.parents:
            roots_str.append(str(parent))
    names = []
    for match in _PY_IMPORT.finditer(text):
        names.extend(part.split()[0] for part in match.group(1).split(",") if part.strip())
    names.extend(match.group(1) for match in _PY_DYNAMIC.finditer(text))
    out = set()
    for dotted in names:
        for root_str in roots_str:
            out.update(_py_module_files(root_str, dotted, index))
    for match in _PY_FROM.finditer(text):
        dots, module, imported = match.groups()
        members = [part.split()[0] for part in imported.strip("()").replace("\n", " ").split(",")
                   if part.strip() and part.strip() != "*"]
        bases_str = [str(parents[len(dots) - 1])] if dots and len(dots) <= len(parents) else roots_str
        mod_rel = module.replace(".", os.sep) if module else ""
        for base_str in bases_str:
            if mod_rel:
                out.update(_py_module_files(base_str, module, index))
                target_str = f"{base_str}{os.sep}{mod_rel}"
            else:
                target_str = base_str
            for member in members:
                out.update(_py_module_files(target_str, member, index))
    for match in _PY_PATH_LITERAL.finditer(text):
        literal = match.group(1).lstrip("./")
        out.update(p for p in by_name.get(literal.rsplit("/", 1)[-1], ())
                   if p.as_posix().endswith("/" + literal))
    out.discard(path)
    return out


def playwright_python_closure() -> Optional[frozenset]:
    """Resolved Python files that can reach a browser: launch seeds, closed over
    files importing, loading (import_module) or naming one by path."""
    if "py-closure" in _setup_scan_cache:
        return _setup_scan_cache["py-closure"]
    texts = _scan_texts(REPO, (".py",))
    closure: Optional[frozenset] = None
    if texts is not None:
        index = {str(path): path for path in texts}
        by_name: dict = {}
        for path in texts:
            by_name.setdefault(path.name, []).append(path)
        importers: dict = {}
        for path, text in texts.items():
            for target in _py_edges(path, text, index, by_name):
                importers.setdefault(target, set()).add(path)
        members = {path for path, text in texts.items() if _PY_BROWSER_SEED.search(text)}
        pending = list(members)
        while pending:
            for importer in importers.get(pending.pop(), ()):
                if importer not in members:
                    members.add(importer)
                    pending.append(importer)
        closure = frozenset(path.resolve() for path in members)
    _setup_scan_cache["py-closure"] = closure
    return closure


def _pytest_targets(suite: Suite) -> Optional[List[Path]]:
    targets = []
    for arg in suite.argv[1:]:
        if not isinstance(arg, str) or arg.startswith("-"):
            continue
        candidate = (suite.cwd / arg.split("::", 1)[0])
        if candidate.suffix == ".py" or candidate.is_dir():
            if not candidate.exists():
                return None
            targets.append(candidate)
    return targets or None


def _suite_needs_browser_cheap(suite: Suite) -> bool:
    """The no-I/O part of suite_needs_browser: kind, isolated proof, or a named surface."""
    if suite.kind not in _SETUP_SKIP_KINDS or isolated_browser_suite(suite):
        return True
    return bool(_BROWSER_HINT.search(" ".join([suite.id, suite.label, *(str(arg) for arg in suite.argv)])))


def suite_needs_browser(suite: Suite) -> bool:
    """True unless the suite provably cannot launch Chromium (fails closed)."""
    if _suite_needs_browser_cheap(suite):
        return True
    try:
        if suite.kind == "vitest":
            specs = _scan_texts(suite.cwd / "src", (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"))
            return specs is None or not (suite.cwd / "src").is_dir() or any(
                _JS_BROWSER_LAUNCH.search(text) for text in specs.values())
        if suite.kind == "pytest":
            closure = playwright_python_closure()
            targets = _pytest_targets(suite)
            if closure is None or targets is None:
                return True
            for config in _PY_PYTEST_CONFIGS[:-1]:
                path = suite.cwd / config
                if path.is_file() and "playwright" in path.read_text(encoding="utf-8", errors="replace").lower():
                    return True
            files = set()
            for target in targets:
                files.update(target.rglob("*.py") if target.is_dir() else (target,))
                folder = target if target.is_dir() else target.parent
                for parent in (folder, *folder.parents):
                    files.add(parent / "conftest.py")
                    if parent == REPO:
                        break
            return any(path.resolve() in closure for path in files if path.is_file())
    except (OSError, ValueError):
        return True
    return False    # tsc: a type check launches nothing


def suite_needs_postgres(suite: Suite) -> bool:
    """Exact: only these suites ever receive the gate database (see run_suite)."""
    return bool(suite.db_gated or suite.uses_database)


def shard_browser_suite(suites: List[Suite]) -> Optional[str]:
    """First planned suite that can launch Chromium, or None. Cheap checks run
    over every suite first, so the repository scan runs only when they leave
    the answer open. Any error names the sentinel "error" (fails closed)."""
    try:
        cheap = next((s.id for s in suites if _suite_needs_browser_cheap(s)), None)
        return cheap or next((s.id for s in suites if suite_needs_browser(s)), None)
    except Exception:  # noqa: BLE001 - fail closed: install the browser
        return "error"


def shard_needs_browser(suites: List[Suite]) -> bool:
    """Whether any planned suite can launch Chromium; True on any error."""
    return shard_browser_suite(suites) is not None


def plan_needs(suites: List[Suite]) -> dict:
    """Read-only setup plan for exactly these suites (leaf.ci.plan-needs.v1)."""
    browser_suite = shard_browser_suite(suites)
    postgres = sorted(s.id for s in suites if suite_needs_postgres(s))
    return {"schema": "leaf.ci.plan-needs.v1", "suite_count": len(suites),
            "suite_ids": sorted(s.id for s in suites),
            "browser": browser_suite is not None, "browser_first_suite": browser_suite,
            "postgres": bool(postgres), "postgres_suites": postgres}


def select_pr_tier(suites: List[Suite], tier: dict) -> List[Suite]:
    ids = {s.id for s in suites}
    selected = set(tier["suite_ids"]) & ids
    new = ids - set(tier["catalog_suite_ids"])
    family_excluded = False
    scopes = tier.get("pr_scopes") or {}
    # Scoped suites kept on a PR only because their scope matched a real diff.
    # Those must run their full command rather than the bounded fail30 catchers.
    scope_retained = set()
    selected.update(new)
    if new:
        print("INFO: mode=tier including new catalog suites: " + ", ".join(sorted(new)))
    try:
        changed = pr_tier_changed_paths()
        if (not isinstance(changed, (list, tuple, set, frozenset))
                or any(not isinstance(path, str) for path in changed)):
            raise ValueError("unavailable or malformed changed paths")
        priority = os.environ.get("LEAF_PRIORITY_SUITES", "")
        priority = json.loads(priority) if priority.startswith("[") else priority.replace(",", " ").split()
        if not isinstance(priority, list) or any(not isinstance(p, str) for p in priority):
            raise ValueError("invalid LEAF_PRIORITY_SUITES")
        selected.update(ids & set(priority))
        rows = web_family_rows(suites)
        path_rules = tier.get("path_rules") or {}
        owned = set()
        for suite in suites:
            row = {"id": suite.id, "command": _fingerprint_argv(suite.argv, cwd=suite.cwd),
                   "cwd": _fingerprint_cwd(suite.cwd), "kind": suite.kind}
            if (any(pr_tier_owns(row, path) for path in changed)
                    or any(pr_tier_path_rule_matches(pattern, path)
                           for pattern in path_rules.get(suite.id, ())
                           for path in changed)):
                owned.add(suite.id)
            if ((not pr_tier_owned_paths(row) and row["kind"] != "vitest")
                    or (suite.id == "web-async-author-stage"
                        and not pr_tier_outside_web_closure(changed))
                    or suite.id in owned):
                selected.add(suite.id)
        event = os.environ.get("CODEBUILD_WEBHOOK_EVENT")
        deferred = (set(PR_TIER_DEFERRED_SCOPES) | set(scopes)) & ids
        overlay = event in {"PULL_REQUEST_CREATED", "PULL_REQUEST_UPDATED", "PULL_REQUEST_REOPENED"}
        main = (event == "PUSH"
                and os.environ.get("CODEBUILD_WEBHOOK_HEAD_REF") == "refs/heads/main")
        required = set()
        if overlay:
            required = pr_tier_deferred_required(rows, changed, scopes, path_rules) & ids
            selected.difference_update(deferred)
            selected.update(required)
            if os.environ.get("LEAF_PR_FAMILY_FILTER") != "0":
                try:
                    records, run_all = load_pr_tier_suite_reads()
                    deferrable = pr_tier_read_deferrable(tier, ids, records) - owned - set(scopes)
                    keep = pr_tier_read_deferred_required(deferrable, records, run_all, changed)
                    skipped = deferrable - keep
                    selected.difference_update(skipped)
                    if skipped:
                        print(f"INFO: mode=tier read-record deferral skipped {len(skipped)} suites "
                              "whose traced reads miss every changed root: " + ", ".join(sorted(skipped)))
                except (OSError, ValueError, UnicodeError, subprocess.SubprocessError) as exc:
                    print(f"INFO: mode=tier read-record deferral unavailable ({type(exc).__name__}); "
                          "keeping the tier")
            selected.update(new | (ids & set(priority)))
            if pr_tier_changed_scoped(changed):
                scope_retained = required & set(scopes)
        elif main:
            # Main keeps every deferred tier member; a PR scope never narrows main.
            selected.update(deferred & (set(PR_TIER_DEFERRED_SCOPES) | set(tier["suite_ids"])))
        selected = pr_tier_closure(selected, ids, tier.get("prerequisites"))
        if overlay:
            # The closure re-adds every unconditional prerequisite. A PR-scoped
            # one (web-build) whose scope this diff misses is dropped again unless
            # a selected suite declares it, or it is new or a priority suite.
            dependencies = tier.get("prerequisites") or {}
            declared = {dep for sid in selected for dep in dependencies.get(sid, ())}
            selected -= ((set(PR_TIER_PREREQUISITES) & set(scopes)) - required - declared
                         - new - set(priority))
        try:
            family = {row["id"] for row in rows if row["cwd"] == "web"
                      or row["id"] in {"studio-walk-regressions", "web-demo-gate"}}
            protected = new | (ids & set(priority)) | (set(PR_TIER_PREREQUISITES) - family)
            # The audited web-family decision can further narrow PR coverage.
            # Main still runs the deferred suites even for web-independent changes.
            if main:
                protected.update(selected & deferred)
            decision, reason = load_web_family_decision()(
                selected, rows, changed,
                protected_ids=protected,
                prerequisites=tier.get("prerequisites"))
            if not isinstance(decision, set) or not decision <= selected or not isinstance(reason, str):
                raise ValueError("invalid family decision")
            removed = selected - decision
            if ((removed and not reason.startswith("removed proven-unaffected web family IDs:"))
                    or not removed <= family - protected):
                raise ValueError("unproven family removal")
            dependencies = tier.get("prerequisites") or {}
            if any(not set(dependencies.get(sid, ())) <= decision for sid in decision):
                raise ValueError("family removal lost a prerequisite")
            selected = decision
            family_excluded = (reason.startswith("removed proven-unaffected web family IDs:")
                               and not selected & family)
            print("INFO: mode=tier " + reason)
        except Exception as exc:
            print(f"INFO: mode=tier retained web family: helper unavailable ({type(exc).__name__})")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"INFO: mode=tier using all suites ({exc})")
        selected = ids
        changed = None
    omitted = sorted(ids - selected)
    if omitted:
        print("INFO: mode=tier omitting catalog suites outside tier and changed tests: " + ", ".join(omitted))
    selected_suites = [s for s in suites if s.id in selected]
    if pr_tier_outside_web_closure(changed):
        selected_suites = [s if s.id in scope_retained else pr_tier_web_catchers(s, tier)
                           for s in selected_suites]
    for suite in selected_suites:
        suite.web_family_safe_exclusion = family_excluded
    return selected_suites


# --------------------------------------------------------------------------- #
# sharding: deterministic partition + result files + fan-in verifier
#
# CI splits the catalog across N isolated runner checkouts (test-gate.yml
# matrix). Isolation is the point: suites share on-disk state inside one
# checkout (jobs.db, the versioned drawing store, authored_tools.json, broker
# ledgers — see the module docstring), so suites run serially by default.
# With --jobs > 1, the shared-state group below still runs serially. Nothing about a suite's
# environment, retry, floor, or log changes under sharding; only WHICH suites
# a given invocation runs.
#
# The completeness proof lives in the fan-in, not in trust: every shard writes
# a result file carrying a fingerprint of the full catalog it partitioned, and
# --verify-shard-results recomputes the partition from ITS OWN checkout and
# refuses unless every shard ran exactly its assigned slice of the exact same
# catalog and every suite passed. A shard silently dropped, duplicated, run
# against a different tree, or run with a hand-typed --only cannot verify.
# --------------------------------------------------------------------------- #

# Measured wall seconds per suite -- scheduling weights for the partition,
# nothing more. Only suites >= ~3s are listed; the long tail defaults.
#
# REFRESHED 2026-08-17 from the shard-result JSONs of runs 32051458666 and
# 32047410329 (CodeBuild, post-#649), taking the max of the two. The previous
# table was measured on ubuntu-latest on 2026-08-04/08-06 and had drifted far
# enough to defeat the packer: `web-async-author-stage` (45.8s) and
# `build-platform-images-workflow` (43.8s) were absent entirely and so
# defaulted to 2.0, while `harness-vitest` (36 -> 10.4) and
# `web-version-restore-proof` (100 -> 61.1) were weighted roughly triple and
# double their real cost. The packer therefore believed every shard carried
# 88-100s while real loads ran 58-122s, and gate-shard-1 was the critical path
# in 5 of the 5 runs sampled -- exactly the failure this comment has always
# warned about. Repacking against real durations: makespan 122s -> 84s on run
# A and 121s -> 83s on run B, a 38-39s (31%) cut against a 77s ideal.
#
# The two runs agree to a median of 0.00s and a 90th percentile of 0.20s per
# suite, so these are near-deterministic, not noisy samples. Re-measure the
# same way after any runner or cache change: a stale weight costs makespan,
# never correctness, but one shard quietly becomes the critical path.
# gate-runner-selftest pins every key here to a registered suite id so a
# rename cannot strand a weight.
_MEASURED_EST_S = {
    # Measured 2026-12-02 from device CI full-mode shard medians (every registered suite >= 5.0 s,
    # with web-vitest-1..6 split 1/6 of measured 3-shard total and server-x04-intake-selection{,-2,-3,-4}
    # split 1/4 of the 407.6 s monolithic suite). Re-measure after any runner or catalog-wide change.
    "build-platform-images-workflow": 73.4,
    "device-agent-tests": 65.3,
    "executor": 23.7,
    "gate-runner-selftest": 38.0,
    "harness-tsc-build": 7.1,
    "harness-tsc-noemit": 14.1,
    "harness-vitest": 99.0,
    "merge-queue-workflow": 20.0,
    "platform": 175.3,
    "platform-addon-settings-api": 9.9,
    "platform-org-invitations": 9.3,
    "platform-sip-r14-exchange": 7.9,
    "platform-sip-r14-sizing": 45.9,
    "platform-sip-r3b-tools": 23.3,
    "platform-sip-r3c-multi-add": 7.0,
    "platform-sip-r3d-conductors": 8.9,
    "platform-sip-r3e-groups": 17.6,
    "platform-sip-r4-jobs": 5.6,
    "platform-sip-r6-outputs": 15.2,
    "platform-sip-w1c-exchange": 10.3,
    "platform-static": 47.3,
    "prewarm-staging-cutover-workflow": 22.0,
    "scripts-ci-read-audit": 9.4,
    "scripts-ci-suite-reads": 56.5,
    "scripts-native-preview-completion": 10.3,
    "scripts-native-preview-service": 15.3,
    "scripts-native-preview-worker": 25.1,
    "scripts-native-release-producer": 20.7,
    "scripts-proof-project": 16.2,
    "scripts-proof-project-pg": 5.5,
    "scripts-proof-project-sizing": 6.0,
    "scripts-proof-string-sizer": 21.3,
    "scripts-solar-w1-studio-autofill": 18.0,
    "scripts-solar-w1-studio-autofill-solve": 16.0,
    "scripts-solar-w1-studio-solve": 29.2,
    "scripts-solar-w1-studio-string-add": 97.2,
    "scripts-solar-w1-studio-string-delete": 34.9,
    "scripts-solar-w1-studio-string-multi-add": 64.2,
    "server-agent-e2e": 5.6,
    "server-agent-gate": 7.1,
    "server-agent-gate-build-plan": 8.6,
    "server-approval-policy": 17.3,
    "server-arlo-lab-inputs": 13.4,
    "server-arlo-review": 5.4,
    "server-auth": 8.0,
    "server-author-stage-status": 8.8,
    "server-authored-tenant-isolation": 15.4,
    "server-backbone": 59.6,
    "server-backedge-author-identity": 6.5,
    "server-branch-dev-publish": 13.3,
    "server-branch-run-receipts": 14.1,
    "server-branch-sync-receipts": 9.6,
    "server-broker-boundary": 8.4,
    "server-build-stage-authority": 12.0,
    "server-c1a-project-read": 7.7,
    "server-campaign-transform": 5.3,
    "server-campaigns": 15.4,
    "server-capabilities-promotion": 5.8,
    "server-cat-oracle": 14.8,
    "server-checkout-crossproc": 63.5,
    "server-contract-freeze": 5.1,
    "server-customization-adversarial": 5.2,
    "server-customization-async-stage": 32.2,
    "server-customization-branch-target": 31.1,
    "server-customization-inline-review": 20.4,
    "server-customization-record-fields-store": 7.4,
    "server-customization-runtime": 26.8,
    "server-customization-stage-grants": 57.3,
    "server-customization-stage-recovery": 31.9,
    "server-customization-stage-status-inline": 40.5,
    "server-customization-tool-target-store": 5.2,
    "server-demo-actor": 8.0,
    "server-demo-actor-postgres": 98.0,
    "server-demo-provisioning-postgres": 21.0,
    "server-demo-sessions": 8.6,
    "server-demo-sessions-postgres": 13.3,
    "server-dependency-health": 17.0,
    "server-deployment-source-identity": 5.8,
    "server-device-relay": 18.8,
    "server-device-store": 18.6,
    "server-device-tools": 17.9,
    "server-devices-router": 11.8,
    "server-drawing-authority-postgres": 17.9,
    "server-drawing-dxf-route": 6.7,
    "server-dwg-local-extract": 7.5,
    "server-dxf-extract-child": 21.1,
    "server-dxf-intake-lines-text": 76.0,
    "server-dynamic-loader": 9.3,
    "server-e2e-golden": 5.2,
    "server-entity-scope-admission": 5.6,
    "server-entity-scope-binding": 50.3,
    "server-estimator-surface": 5.5,
    "server-g1a-canonical-e2e": 11.4,
    "server-guest-fail-closed": 5.5,
    "server-guest-purge": 8.0,
    "server-guest-session-auth": 5.3,
    "server-guest-uploads": 18.9,
    "server-hardening-1c": 6.7,
    "server-hardening-3b": 11.2,
    "server-integration-browser-mount": 6.0,
    "server-integration-element-save": 31.1,
    "server-integration-tools": 96.8,
    "server-investor-demo": 10.6,
    "server-investor-demo-postgres": 20.4,
    "server-job-lanes": 6.2,
    "server-jobs-callbacks-postgres": 11.3,
    "server-jobs-connection-ownership": 13.0,
    "server-jobs-tenant-inflight-cap": 6.3,
    "server-lab-activation": 78.6,
    "server-lab-artifacts": 12.1,
    "server-lab-artifacts-git": 25.7,
    "server-lab-corpus-executor": 41.1,
    "server-lab-corpus-export": 5.5,
    "server-lab-evaluate": 6.1,
    "server-lab-git-authority": 11.7,
    "server-lab-git-cutover": 38.6,
    "server-lab-git-write": 52.4,
    "server-lab-run-store": 31.5,
    "server-lab-runs": 63.0,
    "server-lab-stream": 30.3,
    "server-lab-surface": 21.9,
    "server-lab-widgets": 17.8,
    "server-lab-worker": 55.3,
    "server-live-mutation-plan": 7.8,
    "server-mcp-gateway-authority": 7.1,
    "server-mcp-tenant-registry": 10.1,
    "server-native-preview-job": 5.8,
    "server-native-preview-remote": 30.9,
    "server-native-project-routes": 7.2,
    "server-no-da-imports": 8.8,
    "server-operator-integration-drills": 6.2,
    "server-operator-production-unreachable": 7.4,
    "server-operator-router-authz-negative": 10.7,
    "server-operator-vocab-freeze": 5.3,
    "server-plan-conformance-corpus": 5.5,
    "server-platform-customize": 16.4,
    "server-platform-postgres-startup": 5.5,
    "server-project-drawing-editor": 6.7,
    "server-project-drawing-write": 9.8,
    "server-project-editor-upload-source": 6.1,
    "server-project-material-inspection": 11.8,
    "server-project-preview-source": 10.9,
    "server-project-proof-identity": 17.9,
    "server-project-reference-materials": 7.2,
    "server-project-solar-materialization": 24.9,
    "server-project-solaredge": 62.1,
    "server-project-string-tags": 21.5,
    "server-publication-requests": 5.7,
    "server-reconcile-sessions-authority": 15.0,
    "server-router-authz-negative": 48.3,
    "server-save-plan-version": 6.8,
    "server-sessions-e2e": 20.1,
    "server-sessions-router": 7.2,
    "server-sessions-routes": 8.5,
    "server-sip-r1-routes": 6.4,
    "server-sip-r14-proof": 10.2,
    "server-sip-r3b-chain": 5.9,
    "server-sip-r3b-tools": 55.4,
    "server-sip-r3c-multi-add": 8.8,
    "server-sip-r3d-conductors": 7.3,
    "server-sip-r3e-groups": 12.8,
    "server-sip-r4-runtime": 8.8,
    "server-sip-r5-routes": 15.4,
    "server-sip-r6-artifacts": 119.4,
    "server-sip-r6-read": 24.6,
    "server-sip-r6-routes": 19.0,
    "server-site": 5.1,
    "server-solar-artifacts": 7.4,
    "server-solar-civil-operations": 27.8,
    "server-solar-civil-route": 69.2,
    "server-solar-combiner-graph": 50.2,
    "server-solar-combiner-intake-import": 27.9,
    "server-solar-combiner-units": 38.0,
    "server-solar-design-survives-saves": 20.5,
    "server-solar-electrical-route-bridge": 5.8,
    "server-solar-feeder-graph": 40.0,
    "server-solar-feeder-units": 14.0,
    "server-solar-frames-piles": 50.0,
    "server-solar-graph-date-time": 8.1,
    "server-solar-ground-admission": 5.6,
    "server-solar-ground-compact-consumers": 27.5,
    "server-solar-ground-compact-graph": 14.8,
    "server-solar-ground-compact-string-tools": 17.3,
    "server-solar-ground-conversion": 21.2,
    "server-solar-ground-conversion-evidence": 5.3,
    "server-solar-ground-equipment": 34.7,
    "server-solar-ground-export-currency": 91.5,
    "server-solar-ground-graph-codec": 25.5,
    "server-solar-ground-invalidation": 12.0,
    "server-solar-ground-outlines": 8.1,
    "server-solar-ground-physical-admission": 17.6,
    "server-solar-ground-route-kinds": 8.2,
    "server-solar-ground-shade": 5.2,
    "server-solar-ground-string-decode-memo": 53.2,
    "server-solar-ground-terrain-adapter": 18.8,
    "server-solar-import-sources": 16.9,
    "server-solar-inverter-outputs": 5.1,
    "server-solar-landxml-import": 10.7,
    "server-solar-landxml-route": 13.3,
    "server-solar-local-read": 7.4,
    "server-solar-physical-head": 31.9,
    "server-solar-physical-state": 38.9,
    "server-solar-pvcase-admission": 46.1,
    "server-solar-pvcase-conversion": 8.1,
    "server-solar-pvcase-graph": 28.2,
    "server-solar-pvcase-outputs": 72.9,
    "server-solar-pvcase-sources": 14.0,
    "server-solar-settings-invalidation": 15.8,
    "server-solar-solaredge-flow": 133.2,
    "server-solar-solaredge-import": 9.6,
    "server-solar-solaredge-parse": 9.6,
    "server-solar-solaredge-parse-deadline": 17.9,
    "server-solar-solaredge-pdf": 9.3,
    "server-solar-solaredge-report": 51.6,
    "server-solar-string-tags": 21.2,
    "server-solar-terrain-route": 8.9,
    "server-solar-tool-cable-export": 99.5,
    "server-solar-tool-central-inverter-add": 40.2,
    "server-solar-tool-color-strings": 6.1,
    "server-solar-tool-combiners": 127.7,
    "server-solar-tool-design-presets": 5.8,
    "server-solar-tool-electrical-schedules": 21.1,
    "server-solar-tool-equipment-move": 9.0,
    "server-solar-tool-feeders": 38.3,
    "server-solar-tool-feeders-ground": 13.4,
    "server-solar-tool-guardrails-read": 5.6,
    "server-solar-tool-homeruns": 20.6,
    "server-solar-tool-panel-groups": 16.7,
    "server-solar-tool-panels-from-drawing": 19.6,
    "server-solar-tool-physical-export": 11.5,
    "server-solar-tool-solar-assign-strings": 13.6,
    "server-solar-tool-solar-autofill": 40.4,
    "server-solar-tool-solar-autofill-plan": 95.8,
    "server-solar-tool-solar-elevation-zones": 12.8,
    "server-solar-tool-solar-schedule": 11.4,
    "server-solar-tool-solar-size-strings": 6.8,
    "server-solar-tool-solar-string-midpoint": 23.1,
    "server-solar-tool-solar-string-multi-add": 9.4,
    "server-solar-tool-solar-string-reports": 35.7,
    "server-solar-tool-solaredge-accept": 30.2,
    "server-solar-tool-solaredge-tracking-read": 35.0,
    "server-solar-tool-terrain-read": 16.5,
    "server-solar-tool-trackers-to-panel-groups": 15.7,
    "server-solar-tracker-rows": 6.0,
    "server-solar-tracker-rows-route": 8.8,
    "server-solar-w1-route-consumers": 6.5,
    "server-string-panels-units": 46.2,
    "server-submit-latency-metric": 5.3,
    "server-task-local-state-authority": 11.0,
    "server-tenant-catalog": 8.1,
    "server-tenant-plugin-check": 5.1,
    "server-tenant-publish": 12.2,
    "server-tool-envelopes": 5.6,
    "server-turn-queue": 5.7,
    "server-turn-runner": 29.3,
    "server-ui-wave": 7.0,
    "server-version-plan-route": 8.1,
    "server-version-restore": 13.3,
    "server-w1-authored-reports": 10.2,
    "server-w1-catalog-gates": 6.3,
    "server-w1-commit-solve-adapter": 36.5,
    "server-w1-local-graph-jobs": 10.2,
    "server-w1-local-graph-rail": 7.4,
    "server-w1-rooftop-acceptance": 15.0,
    "server-w1-routes-schedule": 5.1,
    "server-w1-seed-product-path": 7.7,
    "server-w1-solve-commit": 6.6,
    "server-w1-solve-parity": 7.9,
    "server-w1-solve-split": 52.5,
    "server-w1c-commit-solve": 15.3,
    "server-w1c-commit-solve-postgres": 14.9,
    "server-w1c-solve-proposal": 37.4,
    "server-w1c-solve-proposal-postgres": 17.4,
    "server-w2-autofill": 6.1,
    "server-wave2": 9.4,
    "server-wave3": 9.7,
    "server-wave4": 6.4,
    "server-wave5": 8.8,
    "server-write-loop": 13.2,
    "server-x04-intake-selection": 101.9,
    "server-x04-intake-selection-2": 101.9,
    "server-x04-intake-selection-3": 101.9,
    "server-x04-intake-selection-4": 101.9,
    "server-x07-offline": 175.8,
    "studio-walk-regressions": 95.0,
    "web-app-wiring": 47.5,
    "web-async-author-stage": 45.0,
    "web-author-quota-gate": 25.0,
    "web-build": 54.2,
    "web-demo-gate": 28.8,
    "web-ios-ship-surface-proof": 262.0,
    "web-lifecycle-panel-proof": 32.0,
    "web-link-service-flow": 60.0,
    "web-page-service-smoke": 45.0,
    "web-staging-fixes-check": 15.0,
    "web-studio-panels-proof": 48.0,
    "web-studio-panels-proof-2": 45.0,
    "web-version-restore-proof": 42.0,
    "web-version-restore-proof-2": 40.0,
    "web-vitest-1": 211.2,
    "web-vitest-2": 211.2,
    "web-vitest-3": 211.2,
    "web-vitest-4": 211.2,
    "web-vitest-5": 211.2,
    "web-vitest-6": 211.2,
    "web-walk-unit": 11.4,
}
_DEFAULT_EST_S = 2.0


# Bounded PR-tier web-vitest runs only the ~22 fail30 catcher files appended by
# pr_tier_web_catchers() rather than the full 1/6 vitest shard (~211.2 s).
_PR_TIER_BOUNDED_VITEST_EST_S = 35.0


def _is_bounded_web_vitest(suite: Suite) -> bool:
    return (suite.id in _WEB_VITEST_IDS
            and any(arg.startswith("src/") and arg.endswith((".test.js", ".test.jsx"))
                    for arg in suite.argv))


def suite_weight(suite: Suite) -> float:
    if _is_bounded_web_vitest(suite):
        return _PR_TIER_BOUNDED_VITEST_EST_S
    return _MEASURED_EST_S.get(suite.id, _DEFAULT_EST_S)


_PACKER_JOBS_MODEL = 6
_PACKER_MASSIVE_BROWSER_MIN_S = 40.0
_PACKER_EXTRA_HEAVY_BROWSERS = frozenset({
    "studio-walk-regressions",
    "web-link-service-flow",
    "web-demo-gate",
})
_BROWSER_MEMORY_ORDER = (
    "web-studio-panels-proof", "web-author-quota-gate",
    "web-version-restore-proof", "web-async-author-stage",
    "web-lifecycle-panel-proof", "web-ios-ship-surface-proof",
    "web-studio-panels-proof-2", "web-version-restore-proof-2",
)


def _packer_locks(suite: Suite) -> frozenset[str]:
    """Static, host-independent equivalent of lane_resources() for deterministic sharding.

    Never consults host memory or CPU count so every shard and fan-in verifier
    recomputes the exact same partition regardless of container size or OS.
    Assumes the two-lane CI browser-memory topology and keeps web-tree excluding
    both browser-memory lanes, matching lane_resources().
    """
    if not serial_suite_reason(suite):
        return frozenset()
    override = _CONFLICT_RESOURCES_OVERRIDE.get(suite.id)
    if override is not None:
        held = set(override)
        if suite.db_gated or suite.uses_database:
            held.add("postgres")
    else:
        table_reason = _SERIAL_SUITE_REASONS.get(suite.id, "")
        held = set()
        if suite.reset_authored:
            held.add("authored-store")
        if suite.db_gated or suite.uses_database or table_reason == "shared PostgreSQL schema":
            held.add("postgres")
        if table_reason == "shared authored catalog or tool bodies":
            held.add("authored-store")
        isolated_browser = isolated_browser_suite(suite)
        if isolated_browser:
            held.add("browser-memory-" + str(_BROWSER_MEMORY_ORDER.index(suite.id) % 2))
        if suite.cwd == WEB and not isolated_browser:
            held.add("web-tree")
        if suite.cwd == HARNESS:
            held.add("harness-tree")
        if not held and not isolated_browser:
            held.add("legacy-serial")
    if "web-tree" in held:
        held.update(("browser-memory-0", "browser-memory-1"))
    return frozenset(held)


def _lock_chain_after(locks_map: dict, add_locks: frozenset[str], add_w: float) -> float:
    best = max(locks_map.values(), default=0.0)
    if add_locks:
        chain_end = max((locks_map.get(lk, 0.0) for lk in add_locks), default=0.0) + add_w
        if chain_end > best:
            best = chain_end
    return best


def partition_suites(suites: List[Suite], shard_count: int) -> List[List[Suite]]:
    """Deterministic barrier-, lock-, and memory-aware partition of the catalog.

    Models each shard's four sequential execution phases (early-feedback,
    service-smoke, prelude writers, and parallel pool) plus DAG lock-chain
    serialization across shared resources (postgres, web-tree, harness-tree,
    web-vitest, authored-store, browser-memory-0/1) and spreads heavy Chromium
    proofs and web-vitest shards across distinct shards to cap both makespan
    and peak per-shard RSS. Every tie is broken by suite id and lowest shard
    index and no host state is read, so fan-in verification always recomputes
    the identical partition. Within each shard, suites run in catalog order.
    """
    if shard_count < 1:
        raise ValueError("shard_count must be >= 1")
    if shard_count == 1:
        return [list(suites)]
    index_of = {s.id: i for i, s in enumerate(suites)}
    locks_by_id = {s.id: _packer_locks(s) for s in suites}
    weight_by_id = {s.id: suite_weight(s) for s in suites}
    isolated_by_id = {s.id: isolated_browser_suite(s) for s in suites}

    def phase_of(suite: Suite) -> str:
        if suite.id in _EARLY_FEEDBACK_SUITES:
            return "early"
        if suite.id in _SERVICE_SMOKE_SUITES:
            return "smoke"
        if suite.id in _PRELUDE_WRITERS:
            return "prelude"
        return "rest"

    def is_heavy_browser(suite: Suite) -> bool:
        return isolated_by_id[suite.id] or suite.id in _PACKER_EXTRA_HEAVY_BROWSERS

    def sort_key(suite: Suite) -> tuple[int, float, str]:
        phase = phase_of(suite)
        weight = weight_by_id[suite.id]
        locks = locks_by_id[suite.id]
        if phase in ("smoke", "prelude"):
            tier = 0
        elif is_heavy_browser(suite) or suite.id.startswith("web-vitest-") or locks:
            tier = 1
        elif phase == "early":
            tier = 2
        else:
            tier = 3
        return (tier, -weight, suite.id)

    bins: List[List[Suite]] = [[] for _ in range(shard_count)]
    states = [{
        "early_work": 0.0, "early_max": 0.0, "early_locks": {},
        "smoke_work": 0.0,
        "pre_work": 0.0, "pre_max": 0.0, "pre_locks": {},
        "rest_work": 0.0, "rest_max": 0.0, "rest_locks": {},
        "heavy_browsers": 0,
        "massive_browsers": 0,
        "vitest_count": 0,
        "barriers": 0,
        "total_work": 0.0,
        "wall": 0.0,
    } for _ in range(shard_count)]

    def shard_cost(st: dict, phase: str, weight: float, locks: frozenset[str],
                   add_hb: int, add_mb: int, add_vt: int, add_br: int,
                   cur_max_wall: float) -> tuple[float, float, float, float, float]:
        ew = st["early_work"] + (weight if phase == "early" else 0.0)
        em = max(st["early_max"], weight if phase == "early" else 0.0)
        el = _lock_chain_after(st["early_locks"], locks if phase == "early" else frozenset(), weight)
        t_early = max(em, el, ew / _PACKER_JOBS_MODEL)

        t_smoke = st["smoke_work"] + (weight if phase == "smoke" else 0.0)

        pw = st["pre_work"] + (weight if phase == "prelude" else 0.0)
        pm = max(st["pre_max"], weight if phase == "prelude" else 0.0)
        pl = _lock_chain_after(st["pre_locks"], locks if phase == "prelude" else frozenset(), weight)
        t_pre = max(pm, pl, pw / _PACKER_JOBS_MODEL)

        rw = st["rest_work"] + (weight if phase == "rest" else 0.0)
        rm = max(st["rest_max"], weight if phase == "rest" else 0.0)
        rl = _lock_chain_after(st["rest_locks"], locks if phase == "rest" else frozenset(), weight)
        t_rest = max(rm, rl, rw / _PACKER_JOBS_MODEL)

        wall = t_early + t_smoke + t_pre + t_rest
        makespan = max(wall, cur_max_wall)
        delta_wall = wall - st["wall"]
        total = st["total_work"] + weight
        phase_locks = (st["early_locks"] if phase == "early" else
                       st["pre_locks"] if phase == "prelude" else
                       st["rest_locks"])
        own_lock = (max((phase_locks.get(lk, 0.0) for lk in locks), default=0.0) + weight) if locks else 0.0
        # Incremental contention/memory penalty applies ONLY when placing a barrier, browser or vitest
        # suite, so unlocked suites still balance true predicted shard wall time evenly.
        delta_penalty = 0.0
        if add_br:
            delta_penalty += st["barriers"] * 200.0
        if add_mb:
            delta_penalty += st["massive_browsers"] * 500.0 + st["vitest_count"] * 25.0 + st["heavy_browsers"] * 20.0
        if add_vt:
            delta_penalty += st["vitest_count"] * 400.0 + st["massive_browsers"] * 25.0
        if add_hb and not add_mb:
            delta_penalty += st["heavy_browsers"] * 30.0
        # Minimize makespan first; when a lock or prelude on one shard already fixes
        # makespan, prefer zero marginal wall increase, then balance this suite's own
        # lock chain (e.g. postgres/web-tree) and total work so suites never pile onto one shard.
        return (round(makespan + delta_penalty, 6), round(delta_wall, 6),
                round(own_lock, 6), round(total, 6), round(wall, 6))

    for suite in sorted(suites, key=sort_key):
        phase = phase_of(suite)
        weight = weight_by_id[suite.id]
        locks = locks_by_id[suite.id]
        add_hb = 1 if is_heavy_browser(suite) else 0
        add_mb = 1 if (isolated_by_id[suite.id] and weight >= _PACKER_MASSIVE_BROWSER_MIN_S) else 0
        add_vt = 1 if suite.id.startswith("web-vitest-") else 0
        add_br = 1 if phase in ("smoke", "prelude") else 0
        cur_max_wall = max(st["wall"] for st in states)
        target = min(
            range(shard_count),
            key=lambda k: (*shard_cost(states[k], phase, weight, locks, add_hb, add_mb, add_vt, add_br, cur_max_wall), k),
        )
        bins[target].append(suite)
        st = states[target]
        st["total_work"] += weight
        st["heavy_browsers"] += add_hb
        st["massive_browsers"] += add_mb
        st["vitest_count"] += add_vt
        st["barriers"] += add_br
        if phase == "early":
            st["early_work"] += weight
            st["early_max"] = max(st["early_max"], weight)
            if locks:
                end = max((st["early_locks"].get(lk, 0.0) for lk in locks), default=0.0) + weight
                for lk in locks:
                    st["early_locks"][lk] = end
        elif phase == "smoke":
            st["smoke_work"] += weight
        elif phase == "prelude":
            st["pre_work"] += weight
            st["pre_max"] = max(st["pre_max"], weight)
            if locks:
                end = max((st["pre_locks"].get(lk, 0.0) for lk in locks), default=0.0) + weight
                for lk in locks:
                    st["pre_locks"][lk] = end
        else:
            st["rest_work"] += weight
            st["rest_max"] = max(st["rest_max"], weight)
            if locks:
                end = max((st["rest_locks"].get(lk, 0.0) for lk in locks), default=0.0) + weight
                for lk in locks:
                    st["rest_locks"][lk] = end
        t_e = max(st["early_max"], max(st["early_locks"].values(), default=0.0), st["early_work"] / _PACKER_JOBS_MODEL)
        t_p = max(st["pre_max"], max(st["pre_locks"].values(), default=0.0), st["pre_work"] / _PACKER_JOBS_MODEL)
        t_r = max(st["rest_max"], max(st["rest_locks"].values(), default=0.0), st["rest_work"] / _PACKER_JOBS_MODEL)
        st["wall"] = t_e + st["smoke_work"] + t_p + t_r
    return [sorted(b, key=lambda s: index_of[s.id]) for b in bins]


def partition_pr_tier_suites(suites: List[Suite], shard_count: int) -> List[List[Suite]]:
    """Partition PR-tier suites with the barrier-, lock-, and memory-aware packer.

    Bounded web-vitest catchers automatically use _PR_TIER_BOUNDED_VITEST_EST_S
    via suite_weight(), and no hardcoded k=3 overrides pile browser or postgres
    suites onto a single shard.
    """
    return partition_suites(suites, shard_count)


# Source inventory for suites whose conflicts are not expressed by Suite flags
# or an npm/npx executable. Keep ALL conflicts in ONE group, in catalog order.
# The server integration fixtures bind :0, not a fixed host port, but the older
# catalog/author paths still read or write the shared authored store and bodies.
# test_checkout_crossproc.py uses tmp_path stores and no listener: it belongs
# in the weighted pool, not here. test_sessions_e2e.py also binds :0, but its
# fixture runs npm build in the shared harness directory before starting Node.
_SERIAL_SUITE_REASONS = {
    **dict.fromkeys((
        "server-backbone", "server-dynamic-loader", "server-write-loop",
        "server-ui-wave", "server-wave2", "server-wave3", "server-wave4",
        "server-wave5", "server-e2e-golden", "server-catalog-version-pin",
        "server-hardening-3b", "server-sessions-routes",
        "server-authored-tenant-isolation",
    ), "shared authored catalog or tool bodies"),
    # These have live DB cases even though the whole suite is not db_gated.
    # Their fixtures migrate or inspect the same PostgreSQL schema as platform.
    **dict.fromkeys((
        "platform", "platform-static", "server-drawing-authority-postgres",
        "server-agent-gate-postgres", "server-agent-ops-postgres",
        "server-broker-pg-store", "server-guest-caps-postgres",
        "server-jobs-callbacks-postgres", "server-session-store-postgres",
        "server-reconcile-sessions-authority", "server-version-restore",
        "server-operator-authority", "server-operator-credential-rotate",
        "server-operator-external-write", "server-operator-overlay-runbook",
        "server-operator-principals", "server-operator-runbooks",
        "server-operator-stage-release",
    ), "shared PostgreSQL schema"),
    "server-sessions-e2e": "rebuilds shared harness/dist with npm",
    "web-demo-gate": "nested runner rebuilds web/dist and may unpack node_modules",
    "web-proof-preview-contract": "hashes the live web/ tree that web builds rewrite (public/engine, out)",
    "studio-walk-regressions": "nested stack boots services and rebuilds shared production bundle",
    "harness-container-smoke": "fixed compose project and container ports 8130/8150",
    "scripts-proof-project": "inspects harness/dist/scripts/serve.js",
}


# Read-only: no server, port, build, install or write under web/ or ../artifacts/.
# Eight green runs: jobs=3 wall p50 1402-1561s vs ~2900 suite-seconds;
# the web-tree chain alone cost ~1100s. Only audited source readers bypass it.
_WEB_SOURCE_READERS = frozenset({
    "web-customization-check",
    "web-customize-panel-check",
    "web-checkout-identity-check",
    "web-deployed-acceptance-contract",
    "web-deployed-surface-synthetic-acceptance",
    "web-deployed-auth0-spa-origin-acceptance",
    "web-deployed-auth0-production-spa-origin-acceptance",
    "web-collect-staging-auth0-principal-b",
    "web-proof-receipt-contract",
    "web-author-quota-live-proof",
    "web-workbench-id-contract",
    "web-app-wiring",
    "web-project-proof-contract",
    "web-elk-rank",
    "web-ci-prebuilt-contract",
    "web-honesty-ladder",
    "web-tour-anchors",
    "web-composer-contract",
    "web-project-session-binding",
    "web-markdown-contract",
    "web-panel-fold-contract",
    "web-pending-approvals-contract",
    "web-route-scene-contract",
    "web-usage-contract",
    "web-error-classify-contract",
})


# Exact mocked readers admitted by web/scripts/gate-browser-resources.mjs.
# Bind the resource opt-in and lock relaxation to the same command/config shape.
_BROWSER_NPM_PROOFS = {
    "web-version-restore-proof": ("proof:version-restore", "playwright test e2e/local/version-restore.spec.mjs --config playwright.config.mjs --workers=2"),
    "web-version-restore-proof-2": ("proof:version-restore-2", "playwright test e2e/local/version-restore-2.spec.mjs --config playwright.config.mjs --workers=2"),
    "web-author-quota-gate": ("proof:author-quota-gate", "playwright test e2e/author-quota-gate.spec.mjs --config playwright.config.mjs"),
}
_BROWSER_DIRECT_PROOFS = {
    "web-studio-panels-proof": ["playwright.config.mjs", "e2e/campaign-panel.spec.mjs",
        "e2e/recovery-controls.spec.mjs", "e2e/workspace-create-no-prompt.spec.mjs",
        "e2e/viewer-grid-toggle.spec.mjs", "e2e/studio-ux-regressions.spec.mjs",
        "--workers=2"],
    "web-studio-panels-proof-2": ["playwright.config.mjs",
        "e2e/project-page-editor.spec.mjs", "--workers=2"],
    "web-async-author-stage": ["playwright.config.mjs",
        "e2e/async-author-stage.spec.mjs", "--workers=2"],
    "web-lifecycle-panel-proof": ["playwright.lifecycle.config.mjs",
        "e2e/project-lifecycle-panel.spec.mjs", "--workers=2"],
    "web-ios-ship-surface-proof": ["playwright.ios.config.mjs",
        "e2e/ios-ship-surface.spec.mjs", "--workers=1"],
}


def isolated_browser_suite(suite: Suite) -> bool:
    if suite.cwd != WEB or suite.kind != "script":
        return False
    if suite.id in _BROWSER_DIRECT_PROOFS:
        expected = [_npx(), "--no-install", "playwright", "test", "--config",
                    *_BROWSER_DIRECT_PROOFS[suite.id]]
        return suite.argv == expected
    if suite.id in _BROWSER_NPM_PROOFS:
        script, command = _BROWSER_NPM_PROOFS[suite.id]
        if suite.argv != [_npm(), "run", script]:
            return False
        try:
            return json.loads((WEB / "package.json").read_text(encoding="utf-8"))["scripts"][script] == command
        except (OSError, ValueError, KeyError, TypeError):
            return False
    return False


def browser_suite_env(suite: Suite) -> dict:
    return {"LEAF_GATE_BROWSER_SUITE": suite.id} if isolated_browser_suite(suite) else {}


_BROWSER_TWO_LANE_MIN_BYTES = 10 * 2 ** 30


def browser_memory_resource(suite: Suite) -> str:
    # Historical browser peaks reached 3 GiB per lane, and two next dev plus
    # Chromium stacks together reached 8.5 GiB beside web Vitest. Keep unknown
    # and sub-10 GiB hosts to one browser lane; two lanes need 10 GiB visible.
    memory = _effective_mem_bytes()
    lanes = 2 if memory is not None and memory >= _BROWSER_TWO_LANE_MIN_BYTES else 1
    return "browser-memory-" + str(_BROWSER_MEMORY_ORDER.index(suite.id) % lanes)


def run_browser_command(suite: Suite, spawn, *args, **kwargs):
    if kwargs.get("env", {}).get("LEAF_GATE_BROWSER_SUITE") != suite.id:
        return spawn(*args, **kwargs)
    started = monotonic_ns()
    print(f"GATE_BROWSER_BEGIN id={suite.id} monotonic_ns={started}", flush=True)
    result = None
    try:
        result = spawn(*args, **kwargs)
        return result
    finally:
        ended = monotonic_ns()
        status = getattr(result, "returncode", "error")
        print(f"GATE_BROWSER_END id={suite.id} monotonic_ns={ended} exit={status}", flush=True)


def serial_suite_reason(suite: Suite) -> str:
    """A nonempty reason assigns a suite to the one shared-state worker."""
    if suite.reset_authored:
        return "resets shared authored_tools.json"
    if suite.db_gated or suite.uses_database:
        return "shared PostgreSQL through DATABASE_URL"
    if (suite.id in _BROWSER_DIRECT_PROOFS or suite.id in _BROWSER_NPM_PROOFS) and not isolated_browser_suite(suite):
        return "browser resource declaration drift"
    if suite.id in _WEB_SOURCE_READERS:
        return ""
    executable = str(suite.argv[0]).replace("\\", "/").rsplit("/", 1)[-1].lower() if suite.argv else ""
    if executable in ("npm", "npm.cmd", "npm.exe", "npx", "npx.cmd", "npx.exe"):
        return "npm/npx shares node_modules and build outputs in its cwd"
    return _SERIAL_SUITE_REASONS.get(suite.id, "")


# Suites whose conflict is not what their generic rule would say, by id.
# Checked before every rule in conflict_resources().
_CONFLICT_RESOURCES_OVERRIDE = {
    # Runs `npm --prefix harness run build` and clears ports 5275/8230/8240/8250.
    "web-link-service-flow": frozenset({"web-tree", "harness-tree", "link-flow-ports"}),
    # Checks harness/dist/scripts/serve.js existence, so serialize against harness-tree builders.
    "scripts-proof-project": frozenset({"harness-tree"}),
    # Its fixture rebuilds harness/dist with npm before starting Node.
    "server-sessions-e2e": frozenset({"harness-tree"}),
    # The nested runner rebuilds web/dist and may unpack web/node_modules.
    "web-demo-gate": frozenset({"web-tree"}),
    "studio-walk-regressions": frozenset({"web-tree", "harness-tree"}),
    # One fixed compose project on container ports 8130/8150.
    "harness-container-smoke": frozenset({"compose-8130-8150"}),
    # Web Vitest runs leave the web-tree chain but share one web-vitest lock, so
    # only one locked Vitest suite runs in web/ at a time. They read web/src, web/public,
    # web/scripts, vendor and web/node_modules, and write only Vitest's results
    # cache (read and written inside try/catch, used only for file order; shard
    # membership is a sha1 of each path) and the runner's .leaf-ci reporter copy,
    # which the shared lock keeps from being rewritten under a running suite.
    # Studio job 12198 (2026-11-05) ran all three shards at once beside browser
    # suites: shard 3 took 597 s with 5,000 and 30,000 ms timeouts. PR job 18879
    # spent 886 s of a 976 s gate on the web chain, 360 s of it in these shards.
    "web-stage-source-contracts": frozenset({"web-tree", "web-vitest"}),
    **{sid: frozenset({"web-vitest"}) for sid in _WEB_VITEST_IDS},
}

# Suites that rewrite build outputs (web/dist, harness/dist) other suites may
# read without declaring it. They run first, as their own lane-scheduled
# phase, and every one finishes before any other suite starts.
# web-link-service-flow stays out of prelude (it only builds harness/dist under
# its harness-tree lock and never deletes web/.next or web/dist); studio-walk-regressions
# remains in prelude because sameOriginProxy.mjs clears web/.next and rebuilds web/dist.
_PRELUDE_WRITERS = frozenset({
    "web-build", "harness-tsc-build", "web-demo-gate", "server-sessions-e2e",
    "studio-walk-regressions",
})


# These checks consume source/runtime dependencies, not the build outputs
# produced by _PRELUDE_WRITERS. Their observed failures cost seconds while
# browser/native suites cost minutes. Unknown suites remain in the full phase.
# Slow suites (server-sip-r6-routes ~88s, gate-runner-selftest ~77s, web-app-wiring ~48s)
# run in the parallel pool so the early-feedback barrier stays <=16s.
_EARLY_FEEDBACK_SUITES = frozenset({
    # Fast (<1s) static PR-diff test-hygiene guardrail (Wave 10B).
    "test-hygiene-check",
    # Existing inert framework/registration checks run once, before expensive
    # prerequisites, so stale catalog contracts cannot consume a full run.
    "web-stage-source-contracts",
    "harness-tsc-noemit", "server-campaign-dxf-inventory",
    "server-campaign-release-service", "server-entity-scope-admission",
    "server-entity-scope-transport", "server-sip-r5-routes",
    # Existing deterministic Solar authority/registry contracts use patched
    # in-memory graph/blob/transaction fixtures; launcher processes are doubles.
    # They require installed Python dependencies, not writer/build/browser output.
    "server-sip-r3b-chain", "server-sip-r4-jobs", "server-sip-r5-policy",
    "server-sip-r3c-multi-add",
    "server-sip-r3d-conductors", "server-sip-r3e-groups",
    "server-start-leaf-harness-config",
})


_SERVICE_SMOKE_SUITES = frozenset({"web-page-service-smoke"})


class HeavyPrerequisitesFailed(Exception):
    def __init__(self, status, completed):
        self.status, self.completed = status, completed
        super().__init__(f"heavy prerequisites failed with exit {status}")


def conflict_resources(suite: Suite) -> frozenset[str]:
    """The named locks a suite holds while it runs; empty means it conflicts with nothing.

    Admitted isolated browsers drop only their web-tree conflict. A conflict
    no rule recognises falls back to one shared "legacy-serial" lock, so an
    unclassified conflict stays serialised rather than running free.
    """
    if not serial_suite_reason(suite):
        return frozenset()
    override = _CONFLICT_RESOURCES_OVERRIDE.get(suite.id)
    if override is not None:
        # Explicit filesystem/port locks cannot drop a declared database lock.
        return override | (frozenset({"postgres"}) if suite.db_gated or suite.uses_database else frozenset())
    table_reason = _SERIAL_SUITE_REASONS.get(suite.id, "")
    held = set()
    # server/authored_tools.json is reset in place before the suite runs.
    if suite.reset_authored:
        held.add("authored-store")
    # DATABASE_URL points every db-gated or uses_database suite at the one
    # PostgreSQL schema.
    if suite.db_gated or suite.uses_database:
        held.add("postgres")
    # The authored catalog and tool bodies the older author paths read and write.
    if table_reason == "shared authored catalog or tool bodies":
        held.add("authored-store")
    # Live DB cases that migrate or inspect the same schema as platform.
    if table_reason == "shared PostgreSQL schema":
        held.add("postgres")
    # web/node_modules, web/dist, vite dev port 5185, ../artifacts/cat-operator-proof.
    isolated_browser = isolated_browser_suite(suite)
    if isolated_browser:
        held.add(browser_memory_resource(suite))
    if suite.cwd == WEB and not isolated_browser:
        held.add("web-tree")
    # harness/node_modules and harness/dist.
    if suite.cwd == HARNESS:
        held.add("harness-tree")
    # Any other serial reason: one shared lock keeps it serialised.
    return frozenset(held) if held or isolated_browser else frozenset({"legacy-serial"})


def plan_parallel_phases(suites: List[Suite]) -> tuple[List[Suite], List[Suite]]:
    """Split the catalog into the build-output writers and everything else.

    Pure; catalog order is kept inside each list and every suite lands once.

    Until 2026-09-23 --jobs ran every serial suite behind one barrier, one at a
    time, then the pool. Build leaf-ci-leaf-web-demo:ab6b3982 (XLARGE, jobs
    auto=8) measured gate wall 716 s = that barrier 372 s (70 suites) + pool.
    The serial suites conflict only within resource groups (web/npm 197 s,
    authored 117 s, postgres 38 s, sessions-e2e 12 s, demo-gate 5 s), so
    conflict_resources() names one lock per group and run_lanes() runs
    disjoint lanes alongside the pool: modelled at about 390 s, floored by the
    longest single suite (scripts-solar-w1-studio-string-add, about 341 s).
    Only the prelude writers keep a barrier, because what they rewrite is read
    by suites that declare no lock for it.
    """
    prelude = [s for s in suites if s.id in _PRELUDE_WRITERS]
    rest = [s for s in suites if s.id not in _PRELUDE_WRITERS]
    return prelude, rest


def _run_parallel_suite(suite: Suite, log_dir: Path, retry: int) -> tuple[Result, int]:
    # Mirror the serial retry contract without changing the default code path.
    def attempt(number: int, reporting_disabled: bool = False,
                queued_budget_s: Optional[float] = None) -> Result:
        try:
            return run_suite_guarded(suite, log_dir, attempt=number,
                                    **({"reporting_disabled": True} if reporting_disabled else {}),
                                    **({"queued_budget_s": queued_budget_s}
                                       if queued_budget_s is not None else {}))
        except Exception as exc:
            return Result(suite, "FAIL", "err", 0.0,
                          note=f"runner error: {type(exc).__name__}: {str(exc)[:160]}")

    res = attempt(1)
    record_attempt(res, log_dir, 1)
    attempts = res.attempts
    retries = 0
    while res.status == "FAIL" and not res.queued_exhausted and retries < retry:
        retries += 1
        prev_secs = res.seconds
        prev_note = res.note
        prev_queued = res.queued_seconds
        prev_budget = res.queued_budget_used
        res = attempt(attempts + 1, reporting_disabled="reporter_startup_failure" in
                      res.test_report.get("test_report_incomplete_reasons", []),
                      queued_budget_s=max(0.0, QUEUED_BUDGET_S - prev_budget)
                      if prev_budget else None)
        record_attempt(res, log_dir, attempts + 1)
        attempts += res.attempts
        res.seconds += prev_secs
        res.queued_seconds += prev_queued
        res.queued_budget_used += prev_budget
        if res.status == "PASS":
            res.note = (f"flaked; passed on attempt {retries + 1}/{retry + 1}"
                        + (f" (prev: {prev_note})" if prev_note else "")
                        + (f" ({res.note})" if res.note else ""))
    if res.status == "FAIL" and retries > 0 and not res.queued_exhausted:
        res.note = (f"FAIL after {attempts} attempts"
                    + (f" ({res.note})" if res.note else ""))
    return res, attempts


_DEFAULT_RUN_SUITE = run_suite
_DEFAULT_RUN_SUITE_ATTEMPT = _run_suite_attempt
_DEFAULT_RUN_SUITE_GUARDED = run_suite_guarded
_DEFAULT_RUN_PARALLEL_SUITE = _run_parallel_suite

_PY_PYTEST_SUFFIX = ("-q", "--color=no", "-r", "s", "-p", "no:cacheprovider")
_TINY_PYTEST_BATCH_MAX_WEIGHT_S = 10.0
_TINY_PYTEST_BATCH_MAX_SUITES = 12
_TINY_PYTEST_BATCH_MAX_TOTAL_S = 24.0


def _tiny_pytest_batching_enabled() -> bool:
    """Batch tiny unlocked pytest suites only when tracing/readset capture is off."""
    if os.environ.get("LEAF_READSET_DIR", "").strip():
        return False
    if process_capture_enabled():
        return False
    if os.environ.get("LEAF_GATE_FAULT_INJECT", "").strip():
        return False
    if os.environ.get("LEAF_BATCH_TINY_PYTEST", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    if (run_suite is not _DEFAULT_RUN_SUITE
            or _run_suite_attempt is not _DEFAULT_RUN_SUITE_ATTEMPT
            or run_suite_guarded is not _DEFAULT_RUN_SUITE_GUARDED
            or _run_parallel_suite is not _DEFAULT_RUN_PARALLEL_SUITE):
        return False
    return True


def _tiny_pytest_batch_target(suite: Suite) -> Optional[tuple[Path, str]]:
    """Return (resolved_cwd, target_relpath) iff suite is safe to batch with sibling tiny pytests."""
    if suite.kind != "pytest" or suite.read_audit_dir is not None:
        return None
    if (suite.db_gated or suite.uses_database or suite.reset_authored
            or suite.requires_linux or suite.opt_in_env or suite.db_deferred):
        return None
    if suite.allowed_skip_reasons or suite.database_skip_reasons:
        return None
    if (suite.id in _EARLY_FEEDBACK_SUITES
            or suite.id in _SERVICE_SMOKE_SUITES
            or suite.id in _PRELUDE_WRITERS):
        return None
    if suite_weight(suite) >= _TINY_PYTEST_BATCH_MAX_WEIGHT_S:
        return None
    if lane_resources(suite):
        return None
    argv = [os.fsdecode(a) for a in suite.argv]
    suffix_len = len(_PY_PYTEST_SUFFIX)
    if (len(argv) != 4 + suffix_len
            or argv[0] != os.fsdecode(sys.executable)
            or argv[1:3] != ["-m", "pytest"]
            or tuple(argv[-suffix_len:]) != _PY_PYTEST_SUFFIX):
        return None
    target = argv[3]
    if not target or target.startswith("-") or "::" in target or not target.endswith(".py"):
        return None
    cwd = suite.cwd.resolve()
    if not (cwd / target).is_file():
        return None
    return cwd, target


def _plan_tiny_pytest_unlocked_units(
    suites: List[Suite],
    unlocked_indices: List[int],
    weight: List[float],
    jobs: int,
) -> tuple[deque[tuple[int, ...]], dict[int, tuple[Path, str]]]:
    """Group unlocked tiny pytest suites sharing a cwd into small batches; keep others single."""
    if not _tiny_pytest_batching_enabled() or len(unlocked_indices) < 2:
        return deque((i,) for i in unlocked_indices), {}

    singles: List[tuple[int, ...]] = []
    by_cwd: dict[Path, List[tuple[int, str]]] = {}
    targets: dict[int, tuple[Path, str]] = {}
    for i in unlocked_indices:
        spec = _tiny_pytest_batch_target(suites[i])
        if spec is None:
            singles.append((i,))
        else:
            cwd, target = spec
            targets[i] = spec
            by_cwd.setdefault(cwd, []).append((i, target))

    units: List[tuple[int, ...]] = list(singles)
    for cwd, items in by_cwd.items():
        if len(items) < 2:
            units.extend((i,) for i, _ in items)
            continue
        max_batch = min(_TINY_PYTEST_BATCH_MAX_SUITES, max(2, math.ceil(len(items) / max(1, jobs))))
        cur: List[int] = []
        cur_w = 0.0
        cur_paths: set[Path] = set()
        cur_names: set[str] = set()
        for i, target in items:
            resolved = (cwd / target).resolve()
            basename = Path(target).name
            w = weight[i]
            if cur and (len(cur) >= max_batch
                        or cur_w + w > _TINY_PYTEST_BATCH_MAX_TOTAL_S
                        or resolved in cur_paths
                        or basename in cur_names):
                units.append(tuple(cur))
                cur, cur_w, cur_paths, cur_names = [], 0.0, set(), set()
            cur.append(i)
            cur_w += w
            cur_paths.add(resolved)
            cur_names.add(basename)
        if cur:
            units.append(tuple(cur))

    units.sort(key=lambda unit: (-max(weight[i] for i in unit), unit[0]))
    return deque(units), targets


def _resolve_batch_suite_id(raw_path: str, cwd: Path, by_posix: dict[str, str],
                            by_resolved: dict[Path, str]) -> Optional[str]:
    norm = raw_path.replace("\\", "/").lstrip("./")
    sid = by_posix.get(norm)
    if sid is not None:
        return sid
    for base in (cwd, REPO, REPO_PARENT):
        try:
            cand = (base / raw_path).resolve()
        except OSError:
            continue
        sid = by_resolved.get(cand)
        if sid is not None:
            return sid
    return None


def _extract_batch_duration_lines(out: str, cwd: Path, targets: List[str],
                                  batch: List[Suite]) -> dict[str, List[str]]:
    by_resolved = {(cwd / target).resolve(): s.id for s, target in zip(batch, targets)}
    by_posix = {target.replace("\\", "/").lstrip("./"): s.id for s, target in zip(batch, targets)}
    lines_by_id: dict[str, List[str]] = {s.id: [] for s in batch}
    pattern = re.compile(r"^\s*\d+(?:\.\d+)?s\s+(?:setup|call|teardown)\s+(\S+?)(?:::.*)?$")
    for raw in strip_ansi(out).splitlines():
        m = pattern.match(raw)
        if not m:
            continue
        sid = _resolve_batch_suite_id(m.group(1), cwd, by_posix, by_resolved)
        if sid is not None:
            lines_by_id[sid].append(raw)
    return lines_by_id


def _run_pytest_batch(batch: List[Suite], targets: List[str], cwd: Path,
                      log_dir: Path) -> Optional[List[Result]]:
    """Run compatible tiny pytest suites in one subprocess; return per-suite PASS Results
    only if every test attributes cleanly and clears every suite's floor, else None to
    trigger automatic single-suite reruns."""
    log_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="leaf-pytest-batch-") as tmp_dir:
        junit_xml = Path(tmp_dir) / "junit.xml"
        basetemp = Path(tmp_dir) / "basetemp"
        argv = [
            sys.executable, "-m", "pytest", *targets,
            *_PY_PYTEST_SUFFIX,
            "--durations=0", "--durations-min=0",
            f"--basetemp={basetemp}",
            "-o", "junit_family=legacy",
            f"--junitxml={junit_xml}",
        ]
        timeout_s = max(s.timeout_s for s in batch)
        try:
            proc = subprocess.run(
                argv, cwd=str(cwd), env=clean_env(),
                capture_output=True, text=True, timeout=timeout_s,
                encoding="utf-8", errors="replace",
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        batch_wall = time.perf_counter() - t0
        out = _text(proc.stdout) + "\n" + _text(proc.stderr)
        if proc.returncode != 0:
            return None
        batch_counts = parse_pytest(out)
        if (batch_counts["failed"] or batch_counts["errors"]
                or batch_counts["skipped"] or batch_counts["xfailed"]
                or batch_counts["xpassed"] or batch_counts["passed"] <= 0
                or batch_counts["got"] != batch_counts["passed"]):
            return None
        if not junit_xml.is_file():
            return None
        try:
            tree = ET.parse(junit_xml)
            root = tree.getroot()
        except (ET.ParseError, OSError):
            return None

    by_resolved = {(cwd / target).resolve(): s.id for s, target in zip(batch, targets)}
    by_posix = {target.replace("\\", "/").lstrip("./"): s.id for s, target in zip(batch, targets)}
    passed_by_id: dict[str, int] = {s.id: 0 for s in batch}
    time_by_id: dict[str, float] = {s.id: 0.0 for s in batch}

    for tc in root.iter("testcase"):
        if (tc.find("failure") is not None
                or tc.find("error") is not None
                or tc.find("skipped") is not None):
            return None
        file_attr = (tc.attrib.get("file") or "").strip()
        if not file_attr:
            return None
        sid = _resolve_batch_suite_id(file_attr, cwd, by_posix, by_resolved)
        if sid is None:
            return None
        passed_by_id[sid] += 1
        try:
            tc_time = float(tc.attrib.get("time", "0") or 0.0)
        except ValueError:
            tc_time = 0.0
        if math.isfinite(tc_time) and tc_time >= 0.0:
            time_by_id[sid] += tc_time

    if sum(passed_by_id.values()) != batch_counts["passed"]:
        return None

    verdicts = []
    for suite in batch:
        n = passed_by_id[suite.id]
        if n <= 0:
            return None
        counts = {"passed": n, "failed": 0, "errors": 0, "skipped": 0,
                  "xfailed": 0, "xpassed": 0, "got": n, "skip_reasons": []}
        ok, note = coverage_verdict(counts, suite.expected, True, "")
        if not ok:
            return None
        verdicts.append((suite, counts, note.strip()))

    tc_sum = sum(time_by_id.values())
    per_suite_overhead = max(0.0, batch_wall - tc_sum) / len(batch)
    dur_lines_by_id = _extract_batch_duration_lines(out, cwd, targets, batch)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    cmd_str = " ".join(argv)
    results: List[Result] = []
    for suite, counts, note in verdicts:
        secs = time_by_id[suite.id] + per_suite_overhead
        log_path = log_dir / f"{suite.id}.log"
        dur_block = "\n".join(dur_lines_by_id[suite.id])
        log_text = (
            f"$ (cwd={cwd})\n$ {cmd_str}\n"
            f"$ attempt 1 @ {stamp} [batched pytest: {len(batch)} suites, batch_wall={batch_wall:.2f}s]\n\n"
            + (dur_block + "\n" if dur_block else "")
            + f"{counts['passed']} passed in {secs:.2f}s\n"
        )
        log_path.write_text(log_text, encoding="utf-8", errors="replace")
        emit_file_timings(suite, log_text, 1)
        res = Result(suite, "PASS", str(counts["got"]), secs, note=note,
                     log_path=log_path, counts=counts, test_report={})
        res.attempt_seconds = secs
        res.attempts = 1
        record_attempt(res, log_dir, 1)
        results.append(res)
    return results


_LANE_IDLE_WAIT_S = 1.0  # bounded wait before an idle worker re-checks eligibility


def lane_resources(suite: Suite) -> frozenset[str]:
    held = conflict_resources(suite)
    # A legacy web writer must exclude both isolated browser reader lanes.
    # This includes nested builds not classified as prelude writers and future
    # unknown npm suites. It leaves the diagnostic conflict names compatible.
    if "web-tree" in held:
        held = held | frozenset({"browser-memory-0", "browser-memory-1"})
    return held


def run_lanes(suites: List[Suite], log_dir: Path, jobs: int, retry: int,
              fail_fast: bool, completed: dict, state: dict) -> None:
    """Run suites on at most `jobs` workers; suites sharing a resource never overlap.

    A pending suite is eligible when none of its conflict_resources() is held
    and no earlier (catalog order) pending suite shares one of them, so every
    resource sees its suites in catalog order. A free worker takes the eligible
    suite with the highest priority: its own weight plus, for a locked suite,
    the weight still queued behind it on its resources (critical path first);
    ties go to catalog order. Idle workers wait on one condition, bounded and
    re-checked, and exit when nothing is pending or fail-fast stopped admission.

    Results land in `completed` (id -> (Result, attempts)) and the first
    fail-fast red in state["stopped_after"]. Admission and that publication
    share the condition, so after the first red no new suite starts; suites
    already admitted finish, including retries. Early-feedback mode streams
    scrubbed completion blocks; the caller keeps final rows in catalog order.
    Each claim costs O(resources x queue length), never a scan of the catalog.
    """
    if not suites:
        return
    locks = [lane_resources(s) for s in suites]
    weight = [suite_weight(s) for s in suites]
    # With a PostgreSQL slot pool, eligible suites hold "postgres-<k>" instead.
    locks = assign_pg_slots(suites, locks, weight)
    position = {id(s): i for i, s in enumerate(suites)}
    # Pending locked suites per resource in catalog order; only a head may run next.
    queued: dict[str, deque] = {}
    for index, held in enumerate(locks):
        for name in sorted(held):
            queued.setdefault(name, deque()).append(index)
    # Pending lock-free suites, heaviest first, ties by catalog index.
    unlocked_sorted = sorted((i for i, held in enumerate(locks) if not held),
                             key=lambda i: (-weight[i], i))
    unlocked, batch_targets = _plan_tiny_pytest_unlocked_units(
        suites, unlocked_sorted, weight, jobs)
    busy: set = set()
    ready = threading.Condition()

    def pending() -> bool:
        return bool(unlocked) or any(queued.values())

    def claim() -> Optional[tuple[int, ...]]:
        # Caller holds `ready`. Returns the claimed catalog indices, resources taken.
        if state["stopped_after"] is not None:
            return None
        best_unit: Optional[tuple[int, ...]] = None
        best_key = None
        best_is_locked = False
        if unlocked:
            unit = unlocked[0]
            best_unit = unit
            best_key = (-max(weight[i] for i in unit), unit[0])
        for queue in queued.values():
            if not queue:
                continue
            head = queue[0]
            held = locks[head]
            if busy & held or any(queued[name][0] != head for name in held):
                continue
            behind = {i for name in held for i in queued[name]}
            behind.discard(head)
            key = (-(weight[head] + sum(weight[i] for i in behind)), head)
            if best_key is None or key < best_key:
                best_unit, best_key, best_is_locked = (head,), key, True
        if best_unit is None:
            return None
        if best_is_locked:
            head = best_unit[0]
            for name in locks[head]:
                queued[name].popleft()
            busy.update(locks[head])
        else:
            unlocked.popleft()
        return best_unit

    def publish_result(suite: Suite, res: Result, attempts: int) -> None:
        # Caller holds `ready`.
        completed[suite.id] = (res, attempts)
        if state.get("stream_results"):
            # Stream one atomic, scrubbed completion block while
            # other lanes continue; catalog-order rows stay below.
            print(f"GATE_RESULT id={suite.id} status={res.status} "
                  f"seconds={res.seconds:.1f} attempts={attempts} "
                  f"queued_seconds={res.queued_seconds:.1f} "
                  f"note={scrub_evidence(res.note)}", flush=True)
            if res.status == "FAIL":
                for line in failed_suite_evidence([res], max_suites=1,
                                                  tail_lines=6, max_chars=1400):
                    print(line, flush=True)
        if (fail_fast and res.status == "FAIL"
                and state["stopped_after"] is None):
            state["stopped_after"] = suite.id

    def worker(seed: List[Suite]) -> None:
        unit: Optional[tuple[int, ...]] = tuple(position[id(s)] for s in seed) if seed else None
        while True:
            if unit is None:
                with ready:
                    while unit is None:
                        if state["stopped_after"] is not None or not pending():
                            return
                        unit = claim()
                        if unit is None:
                            ready.wait(timeout=_LANE_IDLE_WAIT_S)
            if len(unit) == 1:
                index = unit[0]
                suite = suites[index]
                res, attempts = None, 1
                try:
                    res, attempts = _run_parallel_suite(suite, log_dir, retry)
                except Exception as exc:
                    res = Result(suite, "FAIL", "err", 0.0,
                                 note=f"runner error: {type(exc).__name__}: {str(exc)[:160]}")
                    attempts = 1
                finally:
                    # Release even on a non-Exception escape, so no lane waits on a dead holder.
                    with ready:
                        if res is not None:
                            publish_result(suite, res, attempts)
                        busy.difference_update(locks[index])
                        ready.notify_all()
            else:
                # Batched unlocked tiny pytest suites: single subprocess on green,
                # automatic single-suite rerun on any failure/skip/floor/attribution miss.
                batch_suites = [suites[i] for i in unit]
                batch_cwd = batch_targets[unit[0]][0]
                targets = [batch_targets[i][1] for i in unit]
                try:
                    batch_results = _run_pytest_batch(batch_suites, targets, batch_cwd, log_dir)
                except Exception:
                    batch_results = None
                if batch_results is not None:
                    with ready:
                        for res in batch_results:
                            publish_result(res.suite, res, 1)
                        ready.notify_all()
                else:
                    for suite in batch_suites:
                        if fail_fast:
                            with ready:
                                if state["stopped_after"] is not None:
                                    break
                        res, attempts = None, 1
                        try:
                            res, attempts = _run_parallel_suite(suite, log_dir, retry)
                        except Exception as exc:
                            res = Result(suite, "FAIL", "err", 0.0,
                                         note=f"runner error: {type(exc).__name__}: {str(exc)[:160]}")
                            attempts = 1
                        finally:
                            with ready:
                                if res is not None:
                                    publish_result(suite, res, attempts)
                                ready.notify_all()
            unit = None

    workers = min(jobs, len(suites))
    # The first wave is claimed here, so its picks are deterministic.
    with ready:
        seeds = []
        for _ in range(workers):
            claimed = claim()
            seeds.append([suites[i] for i in claimed] if claimed is not None else [])
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(worker, seed) for seed in seeds]
        for future in futures:
            future.result()


def run_suites_parallel(suites: List[Suite], log_dir: Path, jobs: int,
                        retry: int, fail_fast: bool, *, early_feedback: bool = False,
                        before_heavy_command=None, web_family_required: bool = True,
                        browser_required: bool = True) -> tuple[List[Result], dict]:
    completed = {}
    state = {"stopped_after": None, "stream_results": True}
    early = [s for s in suites if early_feedback and s.id in _EARLY_FEEDBACK_SUITES]
    remaining = [s for s in suites if s not in early]
    # Collect all cheap failures, never retry them or let fail-fast hide one.
    run_lanes(early, log_dir, jobs, 0, False, completed, state)
    early_red = next((s.id for s in early if completed[s.id][0].status != "PASS"), None)
    if early_red is not None:
        state["stopped_after"] = early_red
        for suite in early:
            result = completed[suite.id][0]
            if result.status != "PASS" and result.status != "FAIL":
                result.note = f"early check not proven ({result.status}): {result.note}"
                result.status = "FAIL"
        print(f"EARLY_FEEDBACK RED after={early_red} heavy_started=0", flush=True)
    else:
        if early_feedback:
            print(f"EARLY_FEEDBACK GREEN checks={len(early)}", flush=True)
        if before_heavy_command:
            prerequisite_started = time.perf_counter()
            try:
                status = subprocess.run(
                    before_heavy_command, cwd=REPO, check=False,
                    env={**os.environ, "LEAF_CI_WEB_FAMILY_REQUIRED":
                         "1" if web_family_required else "0",
                         # 0 only when no planned suite can launch Chromium.
                         "LEAF_CI_BROWSER_REQUIRED": "1" if browser_required else "0"}).returncode
            except OSError as exc:
                print(f"heavy prerequisites could not start: {type(exc).__name__}", flush=True)
                status = 127
            if any(s.id in _SERVICE_SMOKE_SUITES for s in remaining):
                print(f"SERVICE_SMOKE prerequisites_exit={status} "
                      f"prerequisites_s={time.perf_counter() - prerequisite_started:.3f}", flush=True)
            if status:
                raise HeavyPrerequisitesFailed(status, completed)
        smoke = [s for s in remaining if s.id in _SERVICE_SMOKE_SUITES]
        remaining = [s for s in remaining if s.id not in _SERVICE_SMOKE_SUITES]
        run_lanes(smoke, log_dir, jobs, 0, False, completed, state)
        smoke_red = next((s.id for s in smoke if completed[s.id][0].status != "PASS"), None)
        if smoke_red is not None:
            state["stopped_after"] = smoke_red
            result = completed[smoke_red][0]
            if result.status == "SKIP":
                result.note = f"service smoke not proven (SKIP): {result.note}"
                result.status = "FAIL"
            print(f"SERVICE_SMOKE RED after={smoke_red} heavy_started=0", flush=True)
        prelude, rest = plan_parallel_phases(remaining)
        if state["stopped_after"] is None:
            run_lanes(prelude, log_dir, jobs, retry, fail_fast, completed, state)
        # A fail-fast red in the prelude must not start any other suite.
        if state["stopped_after"] is None:
            run_lanes(rest, log_dir, jobs, retry, fail_fast, completed, state)
    stopped_after = state["stopped_after"]

    # Final rows stay catalog ordered. Streamed completion blocks above never reorder
    # their FLAKED/skip/audit callouts (or the machine-readable result file).
    results = []
    attempts_by_id = {}
    for suite in suites:
        if suite.id not in completed:
            continue
        res, attempts = completed[suite.id]
        results.append(res)
        attempts_by_id[suite.id] = attempts
        tail = f"{res.got:>4}  {res.seconds:5.1f}s"
        if res.note:
            tail += f"  {res.note}"
        print(f"  ... {suite.id:<22} {res.status:<11} {tail}")
    if stopped_after is not None:
        print(f"  --fail-fast: stopping after {stopped_after}; in-flight suites finished")
    return results, attempts_by_id


def _fingerprint_arg(arg: str, *, parent_relative: bool = False) -> str:
    """Hash a target relative to the checkout, never through the checkout's own directory name or absolute
    location: the relay clones each CI shard into a random /tmp/relay-src.* and the native gate into work/source,
    so a raw `<checkout-name>/platform/...` target made every shard's fingerprint different. Flags, values and
    targets outside the checkout hash unchanged."""
    original = str(arg)
    flag, value = "", original
    if original.startswith("-") and "=" in original:
        flag, value = original.split("=", 1)
        flag += "="
    normalized = value.replace("\\", "/")
    repo_abs = str(REPO).replace("\\", "/")
    name = REPO.name
    for prefix in ((repo_abs, name) if parent_relative else (repo_abs,)):
        if normalized == prefix:
            return flag + "<REPO>"
        if normalized.startswith(prefix + "/"):
            return flag + "<REPO>/" + normalized[len(prefix) + 1:]
    return original


def _fingerprint_argv(argv: List[str], *, cwd=None) -> List[str]:
    """argv[0] is resolved from the ENVIRONMENT (sys.executable, shutil.which
    for npm/npx, Git Bash discovery), so its absolute path legitimately
    differs between jobs of one CI run: shard jobs run setup-node, the
    fan-in does not, and run 30938231420's fan-in resolved a different npm
    than every shard — refusing all eight as fingerprint mismatches. Hash
    the command IDENTITY (interpreter/tool token) instead of its path;
    positional targets and flags still hash raw."""
    if not argv:
        return []
    head = str(argv[0])
    if head == sys.executable:
        head = "<PYTHON>"
    else:
        # String-normalize both separator styles: on Linux, Path() is
        # PosixPath and does NOT split C:\...\npm.cmd at backslashes, so a
        # Windows-shaped path would escape canonicalization there while being
        # canonicalized on Windows — the fingerprint would then depend on the
        # OS that computed it (sol-critic #436 round 3, and the real
        # gate-shard-6 red on run 30940064231).
        name = head.replace("\\", "/").rsplit("/", 1)[-1].lower()
        for ext in (".cmd", ".exe"):
            if name.endswith(ext):
                name = name[: -len(ext)]
        if name in ("npm", "npx", "bash"):
            head = f"<{name.upper()}>"
    return [head] + [_fingerprint_arg(
        str(a), parent_relative=(cwd is not None and Path(cwd).absolute() == REPO_PARENT.absolute()))
        for a in argv[1:]]


def _fingerprint_cwd(cwd: Path) -> str:
    """Every catalog cwd is built from REPO (server/, da/, the repo root, the
    repo PARENT for the platform suites), so what identifies a suite is its
    position RELATIVE to the repo — the absolute prefix in front of it is a
    property of the checkout, not of the catalog.

    Hashing that prefix raw bound the fingerprint to one checkout layout, and
    a per-build checkout root breaks it: CodeBuild-hosted runners check out
    under `/codebuild/output/src<random>/src/...`, a fresh directory PER JOB,
    so on run 32018150977 no two of the eight shards agreed with each other or
    with the fan-in and all eight were refused as "catalog fingerprint
    mismatch" while every suite in them passed. Same class as the argv[0]
    problem `_fingerprint_argv` already solves.

    Separators are normalized to "/" so the token does not depend on the OS
    that computed it, and the result stays fully sensitive: two suites with
    different cwds still hash differently, and a suite that MOVES between
    directories still changes the fingerprint."""
    try:
        rel = os.path.relpath(str(cwd), str(REPO))
    except ValueError:
        # No relative form exists (Windows: a different drive from the repo).
        # Unreachable for a catalog whose every cwd derives from REPO; keep the
        # raw path rather than collapsing two distinct roots onto one token.
        return str(cwd)
    return rel.replace("\\", "/")


def catalog_fingerprint(suites: List[Suite]) -> str:
    """SHA-256 over every field of every suite, so two runs agree on this
    value only when they partitioned the same catalog with the same floors,
    allowlists, and commands.

    It is an intra-run integrity token: compared between the shard jobs and
    the fan-in of a single CI run, or between local runs of one worktree. The
    per-JOB parts of a command are canonicalized out — toolchain LOCATION
    inside argv (see _fingerprint_argv) and the checkout root in front of each
    cwd (see _fingerprint_cwd) — so the value tracks the CATALOG and survives
    a runner that hands every job its own checkout directory."""
    entries = [{
        "id": s.id, "label": s.label, "kind": s.kind, "cwd": _fingerprint_cwd(s.cwd),
        "argv": _fingerprint_argv(s.argv, cwd=s.cwd), "expected": s.expected,
        "allowed_skip_reasons": list(s.allowed_skip_reasons),
        "allowed_vitest_skips": [list(pair) for pair in s.allowed_vitest_skips],
        "reset_authored": s.reset_authored, "db_gated": s.db_gated,
        "uses_database": s.uses_database,
        "requires_linux": s.requires_linux,
        "database_skip_reasons": list(s.database_skip_reasons),
        "opt_in_env": s.opt_in_env, "timeout_s": s.timeout_s,
    } for s in suites]
    blob = json.dumps(entries, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def selection_catalog(root: Path) -> dict:
    """List declarations without importing checkout code or collecting tests."""
    global REPO, REPO_PARENT, SERVER, DA, HARNESS, WEB, AUTHORED_TOOLS, SCRIPTS_DIR
    previous = REPO, REPO_PARENT, SERVER, DA, HARNESS, WEB, AUTHORED_TOOLS, SCRIPTS_DIR
    try:
        REPO = root.absolute()
        REPO_PARENT = REPO.parent
        SCRIPTS_DIR = REPO / "scripts"
        SERVER, DA, HARNESS, WEB = (REPO / name for name in ("server", "da", "harness", "web"))
        AUTHORED_TOOLS = SERVER / "authored_tools.json"
        suites = build_suites()
        if duplicate_suite_ids(suites):
            raise ValueError("duplicate_catalog_id")
        rows = []
        for suite in suites:
            command = _fingerprint_argv(suite.argv, cwd=suite.cwd)
            python_child = command[0] == "<PYTHON>" and "-I" not in command
            row = {
                "id": suite.id, "label": suite.label, "kind": suite.kind,
                "command": command, "cwd": _fingerprint_cwd(suite.cwd),
                "expected": suite.expected, "timeout_s": suite.timeout_s,
                "reset_authored": suite.reset_authored,
                "skip_rules": {"allowed_skip_reasons": list(suite.allowed_skip_reasons),
                               "allowed_vitest_skips": [list(pair) for pair in suite.allowed_vitest_skips],
                               "db_gated": suite.db_gated, "opt_in_env": suite.opt_in_env,
                               "uses_database": suite.uses_database,
                               "database_skip_reasons": list(suite.database_skip_reasons)},
                "collection_identity": None, "test_ids": [], "collection_complete": False,
                "trace_kind": "python" if python_child else "unsupported",
                "python_only": False, "classification": "unclassified",
            }
            if process_capture_enabled() and process_capture_eligible(suite):
                row["capture"] = "linux-process-tree"
            rows.append(row)
        return {"schema": "leaf.ci.catalog.v1", "kind": "web",
                "catalog_sha256": catalog_fingerprint(suites), "suites": rows}
    finally:
        REPO, REPO_PARENT, SERVER, DA, HARNESS, WEB, AUTHORED_TOOLS, SCRIPTS_DIR = previous


# --------------------------------------------------------------------------- #
# tree-bound gate proof (operator decision D3, 2026-08-05)
#
# The fan-in's green verdict is bound to the git TREE hash of the checkout it
# verified, not the commit SHA. A pull_request gate runs on the PR's merge
# preview; the merge that lands on main mints a NEW commit whose tree is
# byte-identical whenever main did not move in between. Binding the proof to
# the tree lets the push-to-main build recognize "these exact bytes already
# passed the full gate" and skip re-running it, while ANY skew — main moved,
# a different merge result, a hand-edited commit — changes the tree and runs
# the full gate. Precedent: leaf_website #200 binds promotion proof to HEAD.
#
# Trust model: this file only proves CONTENT — that a proof document names the
# expected tree and the exact catalog this checkout derives. WHO minted the
# document is deliberately out of scope here: a forged file can claim any
# source, so the consuming workflow establishes provenance from the artifact
# listing's own workflow_run metadata (same-repository origin, gate-workflow
# path) BEFORE this verifier ever opens the file.
#
# SCHEMA 2 (this fix, 2026-09-04): a proof now also carries `audit_suites`, one
# entry per kind="npm-audit" suite this run observed — {id, status, and, ONLY
# when status is PASS, lockfile_blob_sha}. Two rules this buys, both enforced
# by CODE, not by convention:
#   1. verify_gate_proof REFUSES any proof whose audit_suites carries a
#      status of UNAVAILABLE. A registry outage must never become a reusable
#      green skip — this is the one check standing between "npmjs.org was
#      down for five minutes" and "the audit gate silently never runs again
#      for 30 days" (round-1 blocker 2). It runs inside the SAME function the
#      probe job and the fan-in's own re-verify step both already call, so
#      neither needed a workflow change to gain this refusal.
#   2. A proof can only ever be an ancestor for the transitivity rule in
#      verify_shard_results (an UNAVAILABLE audit this run, but the exact same
#      lockfile bytes already passed audit on some earlier tree) when its
#      OWN audit_suites entry for that suite id is PASS. An UNAVAILABLE
#      audit-suite status is recorded here too (never laundered into PASS),
#      but it carries no lockfile_blob_sha and so can never itself serve as
#      the next build's ancestor — the chain can only ever be exactly one
#      real green run long, never an indefinite string of "outage, but
#      blessed by the last outage" proofs.
# Bumping the schema also means an OLD schema-1 proof (minted before this fix)
# is refused outright rather than silently trusted with an assumption about
# fields it never wrote — the correct direction for a proof format gaining a
# new required check.
# --------------------------------------------------------------------------- #
GATE_PROOF_SCHEMA = 2
GATE_PROOF_KIND = "leaf-gate-proof"
_HEX40 = re.compile(r"[0-9a-f]{40}")


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, timeout=60, check=True,
        encoding="utf-8", errors="replace",
    )
    return proc.stdout.strip()


def checkout_tree_identity(repo: Path = REPO) -> tuple[str, str, str]:
    """(tree, head, problem) for the checkout a proof would bind.

    `problem` is non-empty whenever a tree-bound proof would be dishonest:
    not a git checkout, or a working tree that differs from HEAD's committed
    tree (dirty tracked files OR untracked files — the suites ran on the
    working tree, so anything beyond the committed tree means the tree hash
    does not name what was actually tested). CI checkouts are always clean;
    this refusal exists for local runs."""
    try:
        head = _git(repo, "rev-parse", "HEAD")
        tree = _git(repo, "rev-parse", "HEAD^{tree}")
        dirty = _git(repo, "status", "--porcelain")
    except (OSError, subprocess.SubprocessError) as exc:
        return "", "", (f"not a usable git checkout: "
                        f"{type(exc).__name__}: {str(exc)[:160]}")
    if dirty:
        return "", "", ("working tree differs from HEAD (dirty or untracked "
                        "files): a tree-bound proof would attest a tree the "
                        "suites did not run on")
    if not _HEX40.fullmatch(tree) or not _HEX40.fullmatch(head):
        return "", "", "git returned a non-40-hex object id"
    return tree, head, ""


def emit_gate_proof(path: Path, *, fingerprint: str, total: int,
                    repo: Path = REPO,
                    suite_statuses: Optional[dict[str, str]] = None) -> str:
    """Write the tree-bound proof document. Returns '' on success, else the
    reason emission was REFUSED. Never raises and never fabricates: a refusal
    only costs the next identical-tree build its skip (it runs the full gate),
    so the caller must not turn a refusal into a red verdict.

    `suite_statuses` is the {suite_id: status} map this run observed (from the
    shard result files); only entries for kind="npm-audit" suites are ever
    written out, as `audit_suites`, and only a PASS entry also carries the
    CURRENT lockfile_blob_sha (see _lockfile_blob_sha) — an UNAVAILABLE entry
    is recorded honestly but with no blob sha, so it can never serve as a
    transitivity ancestor. EVERY registered kind="npm-audit" suite gets an
    entry, including MISSING when the map is None or lacks that id (an older
    call site, or a suite this run never touched): verify_gate_proof requires
    a PASS for every one of them, so an omitted entry would read as "nothing
    to refuse" and hand out a green skip. Never a fabricated PASS."""
    tree, head, problem = checkout_tree_identity(repo)
    if problem:
        return problem
    audit_suites: list[dict] = []
    statuses = suite_statuses or {}
    for s in build_suites():
        if s.kind != "npm-audit":
            continue
        # An HONEST RECORD, one entry per registered audit suite, always:
        # PASS (with the lockfile blob sha that makes transitivity possible),
        # UNAVAILABLE for a registry outage, or MISSING when this run never
        # reported the suite at all. The entry is never omitted, because
        # verify_gate_proof requires a PASS for EVERY registered audit suite
        # and an absent entry would otherwise read as "nothing to refuse".
        # Minting stays honest; refusing the REUSE is verify's job.
        status = statuses.get(s.id) or "MISSING"
        entry: dict = {"id": s.id, "status": status}
        if status == "PASS":
            sha = _lockfile_blob_sha(s.cwd)
            if sha:
                entry["lockfile_blob_sha"] = sha
        audit_suites.append(entry)
    payload = {
        "schema": GATE_PROOF_SCHEMA,
        "kind": GATE_PROOF_KIND,
        "tree": tree,
        "head_sha": head,
        "catalog_fingerprint": fingerprint,
        "total_suites": total,
        "audit_suites": audit_suites,
        # Informational ONLY. Provenance is established by the consuming
        # workflow from the artifact's workflow_run metadata; nothing may
        # trust this self-reported block.
        "source": {
            "run_id": os.environ.get("GITHUB_RUN_ID", ""),
            "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", ""),
            "event": os.environ.get("GITHUB_EVENT_NAME", ""),
            "workflow": os.environ.get("GITHUB_WORKFLOW", ""),
            "repository": os.environ.get("GITHUB_REPOSITORY", ""),
        },
    }
    try:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    except OSError as exc:
        return f"cannot write proof: {type(exc).__name__}: {str(exc)[:160]}"
    return ""


_REUSED_FROM_KEYS = frozenset({"project", "source_revision", "builds", "result_sha256", "receipt_sha256"})
_REUSED_BUILD_ID = re.compile(r"leaf-ci-leaf-web-demo:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HEX64 = re.compile(r"[0-9a-f]{64}")


def reused_from_problem(reused_from) -> str:
    """Pure: '' when `reused_from` is a well-formed donor record, else the first problem (never raises)."""
    if not isinstance(reused_from, dict):
        return "must be a dict"
    if set(reused_from) != _REUSED_FROM_KEYS:
        return "must contain exactly the donor record keys"
    if reused_from["project"] != "leaf-ci-leaf-web-demo":
        return "wrong project"
    revision = reused_from["source_revision"]
    if not isinstance(revision, str) or not _HEX40.fullmatch(revision):
        return "source_revision must be 40 lowercase hex characters"
    builds = reused_from["builds"]
    if not isinstance(builds, list) or not 1 <= len(builds) <= 8:
        return "builds must be a list of 1 to 8 build ids"
    if any(not isinstance(build, str) or not _REUSED_BUILD_ID.fullmatch(build)
           for build in builds):
        return "builds must contain valid project build ids"
    if len(set(builds)) != len(builds):
        return "builds must be unique"
    for key in ("result_sha256", "receipt_sha256"):
        digests = reused_from[key]
        if not isinstance(digests, list) or len(digests) != len(builds):
            return f"{key} must be a list matching builds in length"
        if any(not isinstance(digest, str) or not _HEX64.fullmatch(digest)
               for digest in digests):
            return f"{key} must contain 64 lowercase hex characters per digest"
    return ""


def device_verdict_problem(data: dict) -> str:
    """Validate selected or full device evidence without inventing suite results."""
    fields = {"schema", "kind", "tree", "mode", "coverage", "device_verdict"}
    if set(data) != fields:
        return f"device proof fields differ: missing {sorted(fields - set(data))}, unexpected {sorted(set(data) - fields)}"
    if type(data["schema"]) is not int:
        return "schema must be integer 2"
    coverage = data["coverage"]
    if coverage not in ("selected", "full"):
        return "coverage must be selected or full"
    verdict = data["device_verdict"]
    fields = {"bucket", "key", "version_id", "sha256", "repository", "head_sha",
              "run_id", "verdict_schema", "mode", "state", "shard_total", "shards"}
    if not isinstance(verdict, dict):
        return "device_verdict must be an object"
    if set(verdict) != fields:
        return f"device_verdict fields differ: missing {sorted(fields - set(verdict))}, unexpected {sorted(set(verdict) - fields)}"
    for key in fields - {"shard_total", "shards"}:
        if not isinstance(verdict[key], str) or not verdict[key].strip():
            return f"device_verdict.{key} must be a non-empty string"
    for key, expected in (("repository", "LEAF-Solar-Design/leaf-web-demo"),
                          ("verdict_schema", "leaf.forge-ci.device-verdict.v1"),
                          ("mode", coverage), ("state", "success")):
        if verdict[key] != expected:
            return f"device_verdict.{key} must be {expected}"
    match = re.fullmatch(
        r"forge-ci-relay/device-verdicts/v1/LEAF-Solar-Design/leaf-web-demo/([0-9a-f]{40})/(dv-[0-9a-f]{16})\.json",
        verdict["key"])
    if not match:
        return "device_verdict.key has invalid format"
    if verdict["head_sha"] != match[1]:
        return "device_verdict.head_sha differs from key"
    if verdict["run_id"] != match[2]:
        return "device_verdict.run_id differs from key"
    if not re.fullmatch(r"[0-9a-fA-F]{64}", verdict["sha256"]):
        return "device_verdict.sha256 must be 64 hex characters"
    total = verdict["shard_total"]
    # The device CI registry decides how many shards a selected run enqueues
    # (1 to 3); full coverage stays exactly 6. Every shard must still succeed.
    if coverage == "selected":
        if type(total) is not int or not 1 <= total <= 3:
            return "device_verdict.shard_total must be integer 1 to 3 for coverage selected"
    elif type(total) is not int or total != 6:
        return f"device_verdict.shard_total must be integer 6 for coverage {coverage}"
    shards = verdict["shards"]
    if not isinstance(shards, list) or len(shards) != total:
        return "device_verdict.shards must be a list matching shard_total"
    seen = set()
    for shard in shards:
        if not isinstance(shard, dict) or set(shard) != {"shard", "run_id", "state"}:
            return "device_verdict.shards entry must have exactly shard, run_id, state"
        index = shard["shard"]
        if type(index) is not int or not 0 <= index < total or index in seen:
            return "device_verdict.shards indices must be exactly 0..shard_total-1, each once"
        seen.add(index)
        if not isinstance(shard["run_id"], str) or not re.fullmatch(r"dv-[0-9a-f]{16}", shard["run_id"]):
            return "device_verdict.shards run_id must be dv-hex16"
        if shard["state"] != "success":
            return "device_verdict.shards state must be success"
    return ""


def verify_gate_proof(proof_path: Path, expect_tree: str, *, allow_device_verdict: bool = False) -> int:
    """Exit code for --verify-gate-proof: 0 only when the document is a
    schema-2 tree-bound gate proof whose tree equals `expect_tree`. Run and
    reused proofs must match THIS checkout's catalog fingerprint and carry
    passing audit_suites. Device-verdict proofs require explicit caller
    opt-in and selected or full device evidence instead of suite results. Runs nothing.

    The UNAVAILABLE check is requirement (1) of the round-1 blocker-2 fix: a
    registry outage must never become a reusable green skip. It runs here,
    inside the ONE function both the reuse probe and the fan-in's own
    tree-identity re-verify step call, so neither needed a workflow change —
    a proof minted while npmjs.org was down (or shown provably unchanged only
    via the lockfile-transitivity rule in verify_shard_results) can never
    itself be replayed as "the audit already ran clean here".

    The fingerprint check is not redundant with tree equality even though the
    catalog is a pure function of the tree: it is what makes that dependence
    CHECKED rather than assumed, so a proof whose recorded catalog does not
    match the one this checkout derives is refused instead of trusted on the
    strength of an equal tree hash. It deliberately does NOT refuse a proof
    minted from a differently-rooted checkout — cwds are hashed relative to
    the repo (see _fingerprint_cwd), because runners that give every job its
    own checkout directory would otherwise refuse every honest proof. Refusal
    is always safe: the caller falls back to running the full gate."""
    expect = (expect_tree or "").strip().lower()
    if not _HEX40.fullmatch(expect):
        print(f"NOT VERIFIED: --expect-tree must be a 40-hex git tree id, "
              f"got {expect_tree!r}")
        return 1
    try:
        data = json.loads(Path(proof_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"NOT VERIFIED: unreadable proof file: "
              f"{type(exc).__name__}: {str(exc)[:160]}")
        return 1
    if not isinstance(data, dict) or data.get("schema") != GATE_PROOF_SCHEMA \
            or data.get("kind") != GATE_PROOF_KIND:
        print("NOT VERIFIED: not a schema-2 leaf-gate-proof document")
        return 1
    tree = data.get("tree")
    if not (isinstance(tree, str) and _HEX40.fullmatch(tree)):
        print(f"NOT VERIFIED: proof carries no 40-hex tree (got {tree!r})")
        return 1
    if tree != expect:
        print(f"NOT VERIFIED: proof is bound to tree {tree}, expected {expect}")
        return 1
    if data.get("mode") == "device-verdict":
        if not allow_device_verdict:
            print("NOT VERIFIED: unknown proof mode 'device-verdict'; only run and reused are accepted")
            return 1
        problem = device_verdict_problem(data)
        if problem:
            print(f"NOT VERIFIED: {problem}")
            return 1
        print(f"VERIFIED mode: device-verdict coverage={data['coverage']}")
        return 0
    suites = build_suites()
    if duplicate_suite_ids(suites):
        print("NOT VERIFIED: catalog has duplicate suite ids; fix "
              "build_suites() first")
        return 1
    fingerprint = catalog_fingerprint(suites)
    if data.get("catalog_fingerprint") != fingerprint:
        print("NOT VERIFIED: proof's catalog fingerprint differs from the one "
              "this checkout derives (a different catalog, or a proof minted "
              "from a differently-rooted checkout); refusing to reuse")
        return 1
    # EVERY registered audit suite must carry a PASS entry. Refusing only
    # UNAVAILABLE would let an absent entry (or an empty list) read as
    # "nothing to refuse" and hand a reusable green skip to a proof that
    # never proved the lockfile clean.
    audit_suites = data.get("audit_suites")
    audit_suites = audit_suites if isinstance(audit_suites, list) else []
    passed = {e.get("id") for e in audit_suites
              if isinstance(e, dict) and e.get("status") == "PASS"}
    not_passed = []
    for s_ in suites:
        if s_.kind != "npm-audit" or s_.id in passed:
            continue
        seen = next((e.get("status") for e in audit_suites
                     if isinstance(e, dict) and e.get("id") == s_.id), None)
        not_passed.append(f"{s_.id}={seen or 'absent'}")
    if not_passed:
        print(f"NOT VERIFIED: proof does not carry a PASS for every audit "
              f"suite ({', '.join(not_passed)}); a registry-outage or "
              f"evidence-free proof is never reused as a green skip, the "
              f"next build must re-run the gate")
        return 1
    mode = data.get("mode", "run")
    if mode not in ("run", "reused"):
        print(f"NOT VERIFIED: unknown proof mode {mode!r}; only run and reused are accepted")
        return 1
    if mode == "reused":
        problem = reused_from_problem(data.get("reused_from"))
        if problem:
            print(f"NOT VERIFIED: reused proof has a malformed reused_from ({problem})")
            return 1
    src = data.get("source") if isinstance(data.get("source"), dict) else {}
    print(f"VERIFIED: gate proof binds tree {tree} on catalog fingerprint "
          f"{fingerprint} (self-reported mint: run {src.get('run_id') or '?'} "
          f"attempt {src.get('run_attempt') or '?'}, event "
          f"{src.get('event') or '?'} — informational; provenance comes from "
          f"the artifact's workflow_run metadata)")
    print(f"VERIFIED mode: {mode}" + (f" from {len(data['reused_from']['builds'])} CI builds" if mode == "reused" else ""))
    return 0


def executed_count(res: Result) -> Optional[int]:
    """Executed tests behind a result row: got minus skipped minus xfailed, the same
    quantity coverage_verdict compares floors against. None for rows that
    carry no test counts at all (tsc / script suites); 0 for suite-level
    SKIPs."""
    if res.status == "SKIP":
        return 0
    c = res.counts
    if not c or "got" not in c:
        return None
    try:
        return int(c["got"]) - int(c.get("skipped", 0)) - int(c.get("xfailed", 0))
    except (TypeError, ValueError):
        return None


def write_result_json(path: str, *, fingerprint: str, total: int,
                      shard_count: int, shard_index: int, selection: str,
                      suites: List[Suite], results: List[Result],
                      attempts_by_id: dict, wall: float,
                      execution_failure: bool = False, mode=None) -> None:
    """One shard's machine-readable outcome, written even when suites failed
    so the fan-in can name the failure instead of reporting a missing shard."""
    entries = []
    for r in results:
        entries.append({
            "id": r.suite.id,
            "status": r.status,
            "got": r.got,
            "executed": executed_count(r),
            "expected": r.suite.expected,
            "attempts": attempts_by_id.get(r.suite.id, 1),
            "seconds": round(r.seconds, 1),
            "queued_seconds": round(r.queued_seconds, 1),
            "note": r.note,
            "test_report": r.test_report,
            **({"vitest_selection": r.vitest_selection} if r.vitest_selection else {}),
        })
    payload = {
        "schema": 1,
        "catalog_fingerprint": fingerprint,
        "total_suites": total,
        "shard_count": shard_count,
        "shard_index": shard_index,
        "selection": selection,
        "suite_ids": [s.id for s in suites],
        "results": entries,
        "executed_total": sum(e["executed"] or 0 for e in entries),
        "any_fail": execution_failure or any(r.status == "FAIL" or
            (r.suite.id in _SERVICE_SMOKE_SUITES and r.status != "PASS") for r in results),
        "wall_seconds": round(wall, 1),
    }
    if mode in ("tier", "selected"):
        payload.update(mode=mode, execution_mode=mode, selection_mode=mode)
        for entry in entries:
            entry["mode"] = mode
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=1), encoding="utf-8")


def _newest_proof_with_passed_audit(prior_proofs_dir: Path, suite_id: str
                                    ) -> Optional[tuple[str, str, str]]:
    """(blob_sha, source_path, tree) from the NEWEST document under
    prior_proofs_dir that is a schema-2 leaf-gate-proof carrying a PASS
    entry for suite_id in its audit_suites -- or None. Deliberately looks at
    ONLY the single newest such file, never falls back to an older one that
    might happen to match: an attacker (or an honest but stale cache) citing
    an ancient proof must never satisfy this on a technicality, and "the
    newest artifact the workflow can see" is exactly what the CI wiring
    downloads into this directory (see test-gate.yml's "Download recent
    gate-proof artifacts" step).

    NEWEST IS THE ARTIFACT ID IN THE FILE NAME, never the file mtime. That
    step downloads candidates newest-created FIRST and copies them in that
    order, so every mtime is the COPY time and mtime order is exactly
    backwards (measured 2026-09-04: the oldest-created proof won). GitHub
    artifact ids increase with creation, and the step names each file
    "<artifact_id>.json", so the id IS the creation order and it survives
    any copy. A file whose stem is not an integer cannot be ranked and is
    SKIPPED rather than guessed at: unrankable is not newest.

    blob_sha is '' (not None) when that file's
    PASS entry carries no lockfile_blob_sha -- a caller comparing shas must
    treat that as a non-match, never a wildcard. Never raises: an unreadable
    directory or a corrupt file is skipped exactly like verify_shard_results'
    own shard parse loop, and the fail-closed direction is always "no match"."""
    try:
        ranked: list[tuple[int, Path]] = []
        for candidate in prior_proofs_dir.rglob("*.json"):
            stem = candidate.stem
            if not stem.isdigit():
                print(f"prior gate proof {candidate.name} is not named "
                      f"<artifact_id>.json; cannot rank it by creation, "
                      f"skipping", file=sys.stderr)
                continue
            ranked.append((int(stem), candidate))
        paths = [c for _, c in sorted(ranked, key=lambda pair: pair[0],
                                      reverse=True)]
    except OSError:
        return None
    for p in paths:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not (isinstance(data, dict) and data.get("schema") == GATE_PROOF_SCHEMA
                and data.get("kind") == GATE_PROOF_KIND):
            continue
        for e in data.get("audit_suites", []) or []:
            if (isinstance(e, dict) and e.get("id") == suite_id
                    and e.get("status") == "PASS"):
                sha = e.get("lockfile_blob_sha")
                return (sha if isinstance(sha, str) else "", str(p),
                       str(data.get("tree", "?")))
    return None


def _shard_suite_statuses(results_dir: Path) -> dict[str, str]:
    """Best-effort {suite_id: status} straight from the schema-1 shard result
    files under results_dir, for emit_gate_proof's audit_suites block. Reads
    the same files verify_shard_results already proved complete; never
    raises, and a missing/corrupt file just costs that file's entries, same
    tolerance as the fan-in's own parse loop."""
    out: dict[str, str] = {}
    for p in sorted(results_dir.rglob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not (isinstance(data, dict) and data.get("schema") == 1):
            continue
        for e in data.get("results", []) or []:
            if isinstance(e, dict) and isinstance(e.get("id"), str) \
                    and isinstance(e.get("status"), str):
                out[e["id"]] = e["status"]
    return out


def verify_shard_results(results_dir: Path, *,
                         prior_proofs_dir: Optional[Path] = None) -> int:
    """Fan-in: prove the shard set covered the exact catalog, exactly once,
    on the same tree, and everything passed. Exit 0 only on that proof — WITH
    ONE EXCEPTION, and it is never a free pass: an UNAVAILABLE npm-audit
    suite (a registry/transport outage, never a lockfile finding — see
    run_npm_audit_suite) never prints the plain PROVEN line. Instead this
    prints "NOT PROVEN BY AUDIT: <suite> unavailable (<reason>)" and exits 0
    ONLY when the audit's own input is provably unchanged: the CURRENT git
    blob sha of the suite's package-lock.json equals the blob sha recorded in
    the NEWEST proof under `prior_proofs_dir` whose audit_suites entry for
    that suite id is PASS (see _newest_proof_with_passed_audit and emit_gate_
    proof's schema-2 note above). No prior_proofs_dir, no matching file, or a
    differing blob sha all FAIL the fan-in with the same distinct line — this
    keeps the merge honest by TRANSITIVITY (same lockfile bytes, previously
    proven clean on some earlier tree) and never by assumption. UNAVAILABLE
    on any OTHER suite kind is treated as shard corruption: that status is
    legitimate only for kind="npm-audit".

    Every check here exists because its absence is a silent hole:
      * missing/duplicate shard  -> a slice of the catalog never ran
      * fingerprint mismatch     -> a shard ran a different catalog or tree
      * suite set != partition   -> someone ran a hand-typed subset
      * results != suite set     -> a shard stopped early (e.g. --fail-fast)
      * executed_total mismatch  -> the file's own arithmetic is broken
    """
    problems: List[str] = []
    parsed: List[tuple] = []
    for p in sorted(results_dir.rglob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and data.get("schema") == 1:
            parsed.append((p, data))
    if not parsed:
        print(f"no shard result files (schema 1) found under {results_dir}")
        return 1

    suites = build_suites()
    if duplicate_suite_ids(suites):
        print("catalog has duplicate suite ids; fix build_suites() first")
        return 1
    fingerprint = catalog_fingerprint(suites)
    suites_by_id = {s.id: s for s in suites}

    shard_counts = {d.get("shard_count") for _, d in parsed}
    if len(shard_counts) != 1 or not isinstance(next(iter(shard_counts)), int):
        problems.append(f"shard files disagree on shard_count: {sorted(map(str, shard_counts))}")
        shard_count = 0
    else:
        shard_count = next(iter(shard_counts))

    shards: dict = {}
    if shard_count >= 1:
        expected_partition = partition_suites(suites, shard_count)
        for path, d in parsed:
            if any(d.get(key) in ("tier", "selected") for key in ("mode", "execution_mode", "selection_mode")):
                mode = next(d[key] for key in ("mode", "execution_mode", "selection_mode")
                            if d.get(key) in ("tier", "selected"))
                problems.append(f"{path.name}: mode={mode} cannot prove a full gate")
            i = d.get("shard_index")
            if not isinstance(i, int) or not (0 <= i < shard_count):
                problems.append(f"{path.name}: shard_index {i!r} outside 0..{shard_count - 1}")
                continue
            if i in shards:
                problems.append(f"shard {i}: reported more than once")
                continue
            shards[i] = d
            if d.get("catalog_fingerprint") != fingerprint:
                problems.append(
                    f"shard {i}: catalog fingerprint mismatch — it partitioned a "
                    f"different catalog (different tree, floors, or commands)")
            want_ids = [s.id for s in expected_partition[i]]
            if d.get("suite_ids") != want_ids:
                problems.append(
                    f"shard {i}: suite set differs from the deterministic "
                    f"partition for index {i}")
            # Shape first: a corrupt file must produce a NAMED problem, not an
            # uncaught exception that hides which shard was corrupt.
            raw_entries = d.get("results")
            if not isinstance(raw_entries, list):
                problems.append(f"shard {i}: results is not a list (corrupt result file)")
                raw_entries = []
            entries = [e for e in raw_entries if isinstance(e, dict)]
            if len(entries) != len(raw_entries):
                problems.append(
                    f"shard {i}: {len(raw_entries) - len(entries)} non-object "
                    f"result entr(ies) (corrupt result file)")
            result_ids = sorted(e.get("id", "") for e in entries)
            if result_ids != sorted(d.get("suite_ids", [])):
                problems.append(
                    f"shard {i}: results do not cover its suite set exactly "
                    f"(early stop, or a result for a suite it did not own)")
            claimed = d.get("executed_total")
            actual = sum((e.get("executed") or 0) for e in entries)
            if claimed != actual:
                problems.append(f"shard {i}: executed_total {claimed} != per-suite sum {actual}")
            # Statuses are an allowlist, not a denylist: rejecting only the
            # literal FAIL would let a corrupt file carrying any OTHER value
            # (say NOT_RUN) count as complete passing coverage — fail-open in
            # the acceptance instrument (sol-critic #436 round 1). UNAVAILABLE
            # (a registry/transport outage on an audit-style suite, never a
            # lockfile finding) is recognized alongside PASS/FAIL/SKIP; the
            # FAIL-only check below is what keeps it from ever counting as a
            # failed shard.
            unknown = [f"{e.get('id')}={e.get('status')!r}"
                       for e in entries
                       if e.get("status") not in ("PASS", "FAIL", "SKIP", "UNAVAILABLE")]
            if unknown:
                problems.append(
                    f"shard {i}: unrecognized status(es): {', '.join(unknown)}")
            # A recognized status can still prove nothing ran (sol-critic #436
            # round 2): a fabricated PASS with executed 0 clears every other
            # check, and a fabricated suite-level SKIP is only legitimate for
            # suites that HAVE a suite-level skip gate. The verifier holds the
            # real catalog, so it re-checks both against the suite's own
            # configuration — the same quantities coverage_verdict enforced
            # inside the shard.
            for e in entries:
                suite = suites_by_id.get(e.get("id"))
                if suite is None:
                    continue  # already named by the suite-set checks
                status = e.get("status")
                executed = e.get("executed")
                if status == "PASS":
                    # type() is int, NOT isinstance: bool subclasses int, so a
                    # corrupt `executed: true` would satisfy isinstance and
                    # clear a floor of 1 (sol-critic #436 round 4). Negative
                    # counts are equally meaningless and refused.
                    related = (suite.id in _WEB_VITEST_IDS
                               and suite.kind == "vitest" and suite.cwd == WEB
                               and load_vitest_related_selection() is not None
                               and vitest_related_selection.valid_related_result(
                                   e.get("vitest_selection"), executed))
                    if related:
                        pass  # The graph may legitimately contain zero tests on this shard.
                    elif suite.expected is not None:
                        if (type(executed) is not int or executed < 0
                                or executed < suite.expected):
                            problems.append(
                                f"shard {i}: {suite.id} PASS with executed "
                                f"{executed!r} below its floor {suite.expected}")
                    elif suite.kind in ("pytest", "vitest") and (
                            type(executed) is not int or executed < 1):
                        problems.append(
                            f"shard {i}: {suite.id} PASS with no executed tests")
                elif status == "SKIP" and not (suite.db_gated or suite.opt_in_env):
                    problems.append(
                        f"shard {i}: {suite.id} SKIP but the suite has no "
                        f"suite-level skip gate")
                elif status == "UNAVAILABLE" and suite.kind != "npm-audit":
                    problems.append(
                        f"shard {i}: {suite.id} UNAVAILABLE but is not an "
                        f"npm-audit suite (that status is legitimate only "
                        f"for a registry/transport outage on "
                        f"kind=\"npm-audit\")")
            failed = [e.get("id") for e in entries if e.get("status") == "FAIL"]
            if failed:
                problems.append(f"shard {i}: FAILED suites: {', '.join(map(str, failed))}")
            elif d.get("any_fail"):
                problems.append(f"shard {i}: any_fail set without a FAIL row (corrupt result file)")
        missing = [i for i in range(shard_count) if i not in shards]
        if missing:
            problems.append(f"missing shard result(s): {missing}")

        covered = [sid for i in sorted(shards) for sid in shards[i].get("suite_ids", [])]
        catalog_ids = [s.id for s in suites]
        if not missing and sorted(covered) != sorted(catalog_ids):
            never_ran = sorted(set(catalog_ids) - set(covered))
            extras = sorted(set(covered) - set(catalog_ids))
            problems.append(
                f"union of shard suite sets != catalog "
                f"(never ran: {never_ran or '-'}; unknown: {extras or '-'})")

    def _dict_entries(d):
        raw = d.get("results")
        return [e for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []

    npass = sum(1 for d in shards.values() for e in _dict_entries(d)
                if e.get("status") == "PASS")
    nskip = sum(1 for d in shards.values() for e in _dict_entries(d)
                if e.get("status") == "SKIP")
    executed = sum(d.get("executed_total") or 0 for d in shards.values())
    slowest = max((d.get("wall_seconds") or 0 for d in shards.values()), default=0)
    print(f"shard fan-in: {len(shards)}/{shard_count or '?'} shards, "
          f"suites {npass} PASS {nskip} SKIP, executed {executed}, "
          f"slowest shard {slowest}s")
    if problems:
        for problem in problems:
            print(f"NOT PROVEN: {problem}")
        return 1

    entries_by_id: dict[str, dict] = {}
    for d in shards.values():
        for e in _dict_entries(d):
            if isinstance(e.get("id"), str):
                entries_by_id[e["id"]] = e
    unavailable_ids = sorted(sid for sid, e in entries_by_id.items()
                             if e.get("status") == "UNAVAILABLE")

    if unavailable_ids:
        # Never the plain PROVEN line for this run: every UNAVAILABLE suite
        # gets its own distinct callout (grep-able by the "NOT PROVEN BY
        # AUDIT:" prefix), and the fan-in's exit code depends on whether EVERY
        # one of them can cite an unbroken lockfile-blob chain back to a real
        # PASS -- never on assuming the outage is harmless.
        transitivity_ok = True
        for sid in unavailable_ids:
            entry = entries_by_id[sid]
            print(f"NOT PROVEN BY AUDIT: {sid} unavailable "
                  f"({entry.get('note') or 'no reason recorded'})")
            suite = suites_by_id.get(sid)
            current_sha = _lockfile_blob_sha(suite.cwd) if suite is not None else ""
            found = (_newest_proof_with_passed_audit(prior_proofs_dir, sid)
                     if prior_proofs_dir is not None else None)
            if not current_sha:
                transitivity_ok = False
                print(f"NOT PROVEN BY AUDIT: {sid} transitivity failed: this "
                      f"checkout's own lockfile blob sha is unreadable")
            elif found is None:
                transitivity_ok = False
                print(f"NOT PROVEN BY AUDIT: {sid} transitivity failed: no "
                      f"prior gate-proof artifact with a PASSED audit is "
                      f"visible under {prior_proofs_dir or '(none given)'}")
            else:
                candidate_sha, candidate_path, candidate_tree = found
                if candidate_sha != current_sha:
                    transitivity_ok = False
                    print(f"NOT PROVEN BY AUDIT: {sid} transitivity failed: "
                          f"lockfile blob {current_sha} differs from the "
                          f"newest passed-audit proof {candidate_path} (tree "
                          f"{candidate_tree}, blob "
                          f"{candidate_sha or '(none recorded)'})")
                else:
                    print(f"NOT PROVEN BY AUDIT: {sid} transitivity holds: "
                          f"lockfile blob {current_sha} unchanged since "
                          f"{candidate_path} (tree {candidate_tree})")
        if not transitivity_ok:
            return 1
        print("NOT PROVEN BY AUDIT: registry unavailable this run for "
              f"{', '.join(unavailable_ids)}, but every one is provably "
              "unchanged since a prior PASSED audit (lockfile-blob "
              "transitivity) -- treated as proven for THIS run only: the "
              "proof this run emits records the UNAVAILABLE status honestly "
              "and carries no fresh blob sha, so it can never itself serve "
              "as a future transitivity ancestor")
        return 0

    print("PROVEN: every suite in the catalog ran exactly once on one catalog "
          "fingerprint and passed")
    return 0


# --------------------------------------------------------------------------- #
# scoreboard
# --------------------------------------------------------------------------- #
def scrub_evidence(text: str) -> str:
    """Remove credentials and terminal controls before evidence reaches stdout."""
    if not isinstance(text, str):
        return ""
    try:
        text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", text)
        text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-_]", "", text)
        text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)
        text = re.sub(r"(?i)\b(?:Bearer|Basic)[ \t]+[^\s\"'<>;,]+",
                      "[redacted]", text)
        text = re.sub(
            r"(?i)(\b[\w.-]*(?:key|token|secret|password|passwd|authorization|cookie|credential)"
            r"\b[\"']?[ \t]*[=:][ \t]*)(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s,;]+)",
            lambda match: match.group(1) + "[redacted]", text)
        text = re.sub(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", "[redacted]", text)
        text = re.sub(r"\beyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",
                      "[redacted]", text)
        text = re.sub(r"([A-Za-z][A-Za-z0-9+.-]*://)[^\s/@]+:[^\s/@]*@",
                      r"\1[redacted]@", text)
        text = re.sub(
            r"[A-Za-z0-9+/_=-]{40,}",
            lambda match: "[redacted]" if (
                re.search(r"[A-Za-z]", match.group()) and
                re.search(r"[0-9]", match.group())
            ) else match.group(), text)
        return text
    except Exception:
        return ""


def failed_suite_evidence(results, *, max_suites=5, tail_lines=30,
                          max_chars=3000, max_file_bytes=4 * 1024 * 1024) -> list[str]:
    """Return small, scrubbed evidence blocks from the last attempt of red suites."""
    failed = [r for r in results if r.status == "FAIL"]
    output = []
    for r in failed[:max(0, max_suites)]:
        heading = f"FAILED SUITE EVIDENCE: {scrub_evidence(r.suite.id)}"
        try:
            if r.log_path is None:
                raise OSError("absent log path")
            with open(r.log_path, "rb") as log:
                log.seek(0, os.SEEK_END)
                log.seek(max(0, log.tell() - max(0, max_file_bytes)))
                text = log.read(max(0, max_file_bytes)).decode("utf-8", errors="replace")
        except (OSError, TypeError, ValueError):
            block = [heading, "  log is unavailable"]
        else:
            header = re.compile(r"^\$ (?:attempt \d+ @ |\(cwd=)")
            # Dev-server progress/warnings can bury the browser failure. Keep
            # genuine server errors, but exclude ordinary WebServer chatter.
            server_error = re.compile(
                r"(?i)(?:error:|exception:|traceback|fatal\b|failed to|could not|unhandled)")
            lines = [line for line in scrub_evidence(text).splitlines()
                     if not header.match(line) and not (
                         line.lstrip().startswith('[WebServer]')
                         and not server_error.search(line))]
            playwright_failure = re.compile(r"^\s*(?:[\u2718\u00d7x]\s+\d+\b|\d+\)\s+)")
            spec_path = re.compile(r"\S+\.spec\.[cm]?[jt]sx?(?::\d+){1,2}\b")
            # Passing titles can contain words such as 'failed' or 'refused'.
            # Prefer an actual Playwright failure marker with its source path.
            first = next((line for line in lines if playwright_failure.search(line)
                          and spec_path.search(line)), None)
            durations = re.compile(r"^\s*\d+(?:\.\d+)?s\s+(?:call|setup|teardown)\s")
            for pattern in (r"^E\s", r"^FAILED\s", r"^not ok\s",
                            r"(?i)\b(error|exception|traceback|failed|fatal|panic|cannot|refused|timed out)\b"):
                if first is not None:
                    break
                first = next((line for line in lines if not durations.match(line)
                              and re.search(pattern, line)
                              and not re.match(r"^\s*[\u2713\u2714]\s+\d+\b", line)), None)
            first = first or "none matched"
            nonempty = [line for line in lines if line.strip()]
            tail = nonempty[-tail_lines:] if tail_lines > 0 else []
            block = [heading, f"  first error: {scrub_evidence(first)[:400]}"]
            assertion = next((line for line in lines if line.lstrip().startswith("Error:")), None)
            frame = next((line for line in lines if re.search(
                r"^\s*at\s+.*\S+\.spec\.(?:mjs|ts):\d+\b", line)), None)
            seen = {first}
            for label, line in (("assertion", assertion), ("spec frame", frame)):
                if line is not None and line not in seen:
                    block.append(f"  {label}: {scrub_evidence(line)[:400]}")
                    seen.add(line)
            block.append("  tail:")
            block.extend(line[:300] for line in tail)
        output.extend("\n".join(block)[:max(0, max_chars)].splitlines())
    omitted = len(failed) - max(0, max_suites)
    if omitted > 0:
        output.append(f"FAILED SUITE EVIDENCE: {omitted} more failed suites not shown")
    return output


def print_scoreboard(results: List[Result], log_dir: Path, wall: float,
                     selection: str = NO_FILTER) -> None:
    def emit(*values):
        if selection.startswith("mode=tier ") and values:
            print("mode=tier", *values)
        else:
            print(*values)

    rows = []
    for r in results:
        if r.suite.expected is None:
            exp = "-"
            got_cell = r.got
        else:
            # ">=N", never a bare number: a floor is a minimum, not an
            # equality, so the column must not invite a reader to compare
            # it against GOT as if EXP == GOT were the pass condition.
            exp = f">={r.suite.expected}"
            executed = executed_count(r)
            # GOT mirrors the same executed (skip-adjusted) count the floor
            # is actually checked against, so a suite that only cleared its
            # raw test count via skips cannot LOOK floor-satisfied here while
            # having FAILED the real check.
            got_cell = str(executed) if executed is not None else r.got
        rows.append((r.suite.label, exp, got_cell, r.status, f"{r.seconds:5.1f}", r.note))

    headers = ("SUITE", "EXP", "GOT", "RESULT", "SECS", "NOTE")
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(str(cell)))
    widths[0] = min(widths[0], 40)
    # A full UNAVAILABLE note ("registry unavailable (...): ... after 3
    # attempts; NOT PROVEN BY AUDIT: ...") can run past 200 characters and
    # stretch the whole table (the "="*len(line) rule) to match (round-1
    # nit 4) — cap it here and truncate in fmt() below. Nothing is lost: the
    # UNAVAILABLE callout right after this table (search "NOT PROVEN BY
    # AUDIT:") always prints the note in full, and the shard/log-dir JSON
    # never truncates it either.
    widths[5] = min(widths[5], 100)

    def fmt(row) -> str:
        cells = []
        for i, cell in enumerate(row):
            cell = str(cell)
            if i == 5 and len(cell) > widths[5]:
                cell = cell[:widths[5] - 1] + "…"
            if i in (1, 2, 3, 4):
                cells.append(cell.rjust(widths[i]))
            else:
                cells.append(cell.ljust(widths[i]))
        return "  ".join(cells).rstrip()

    line = "-" * (sum(widths) + 2 * (len(headers) - 1))
    emit()
    emit("=" * len(line))
    emit("  leaf-web-demo -- GATE SCOREBOARD")
    emit("=" * len(line))
    emit(fmt(headers))
    emit(line)
    for row in rows:
        emit(fmt(row))
    emit(line)

    npass = sum(1 for r in results if r.status == "PASS")
    nfail = sum(1 for r in results if r.status == "FAIL")
    nskip = sum(1 for r in results if r.status == "SKIP")
    nunavailable = sum(1 for r in results if r.status == "UNAVAILABLE")
    total_tests = sum(r.counts.get("passed", 0) for r in results)
    total_skipped = sum(r.counts.get("skipped", 0) for r in results)
    emit(f"  suites: {npass} PASS  {nfail} FAIL  {nskip} SKIP  "
          f"{nunavailable} UNAVAILABLE   "
          f"| test cases passed: {total_tests}  skipped: {total_skipped}   "
          f"| wall: {wall:.1f}s")
    # The counts above are only meaningful next to WHICH suites they counted.
    # Echo the selection so a scoreboard can be checked against the command that
    # produced it instead of being trusted to answer the question that was asked.
    emit(f"  filter: {selection}")
    emit(f"  logs:   {log_dir}")

    # A suite that only went green on a retry is NOT the same as a green suite,
    # and one annotated row inside a 90-row scoreboard is easy to miss. Call the
    # flakes out by name so "the gate passed" cannot quietly mean "the gate
    # passed the second time".
    flaked = [r.suite.id for r in results if r.status == "PASS" and "flaked" in r.note]
    if flaked:
        emit(f"  FLAKED (passed only on retry, so this run's green is soft): "
              f"{', '.join(flaked)}")
    allskip = [r.suite.id for r in results if r.status == "SKIP" and r.got == "0"]
    if allskip:
        emit(f"  NO COVERAGE (every test skipped, host artifact absent): "
              f"{', '.join(allskip)}")
    # A registry outage is a distinct outcome, not a failed gate, and a single
    # row in a long scoreboard is exactly as easy to miss as a flake -- call it
    # out by name so the merge step (and a human skimming CI) can see it
    # without diffing every row. Every callout line is printed with the
    # literal "NOT PROVEN BY AUDIT: " prefix at its own start — never just
    # echoing the note verbatim — so it is a structurally distinct, grep-able
    # marker distinct from the row's NOTE column (which never starts a line
    # with that text; the row always starts with the suite label). round-1
    # blocker 3: the prior version printed the bare note when one was
    # present, which happened to ALSO contain this phrase mid-string (see
    # run_npm_audit_suite), so a test asserting the phrase appeared anywhere
    # in stdout passed even with this whole block deleted — the row's own
    # NOTE column already carried it.
    for r in results:
        if r.status == "UNAVAILABLE":
            detail = r.note or f"{r.suite.id} registry unavailable"
            emit(f"  NOT PROVEN BY AUDIT: {detail}")
    for evidence_line in failed_suite_evidence(results):
        emit(evidence_line)
    emit("=" * len(line))


# --jobs auto sizing. Measured 2026-09-23 on leaf-ci-leaf-web-demo (428 suites):
# 8 vCPU / 15 GB ran jobs 4 = 1048 s, jobs 6 = 982 s, jobs 8 = 975 s.
# At 8 workers pool suite-seconds inflate x1.57 (browser suites x1.8-1.96), so a worker needs ~2 vCPU.
# Round CPU workers half up: job 12613's 3 CPU / 12 GiB ran serially into the deadline.
_AUTO_CPUS_PER_WORKER = 2
# Browser suites peaked near 3 GiB per worker in 2026-09. Isolated browsers
# additionally hold browser-memory lanes: at most two on >=6 GiB hosts, one
# otherwise. Other browser suites retain web-tree; Vitest retains web-vitest.
# 2 GiB per worker lets an 8 CPU / 8 GiB worker run 4 jobs instead of 2 (2026-11-07, unmeasured until the first full run).
_AUTO_GIB_PER_WORKER = 2
# Conflict lanes (#1400) and the graph memo (#1402) removed the old floor; on 36 vCPU XLARGE,
# 2026-09-24, gate wall was 276 s at 8, 227 s at 12, 207 s at 16 workers, 0 FAIL/RETRY each.
# 16 is also --jobs' own upper bound.
_AUTO_MAX_JOBS = 16
# Bounded read for one cgroup or /proc file; these are a few bytes (meminfo ~1.5 KB).
_AUTO_READ_LIMIT = 8192


def resolve_auto_jobs(cpus: float, mem_bytes: int | None) -> int:
    """Pure: min(cpu_bound, mem_bound, 16), at least 1.

    Uses ~2 CPUs and 2 GiB per worker on smaller/8-GiB containers (keeping 8 CPU / 8 GiB at 4,
    and Job 12613's 3 CPU / 12 GiB at 2 via half-up CPU rounding), and scales to 6 workers on
    8-CPU >=10 GiB containers (measured 8 vCPU / 15 GiB: jobs=6 beats jobs=4).
    """
    if cpus >= 8 and (mem_bytes is None or mem_bytes >= 10 * 2 ** 30):
        cpu_bound = int((cpus * 3) // 4)
        mem_bound = int((mem_bytes * 3) // (5 * 2 ** 30)) if mem_bytes is not None else _AUTO_MAX_JOBS
        return max(1, min(cpu_bound, mem_bound, _AUTO_MAX_JOBS))
    bounds = [int((cpus + _AUTO_CPUS_PER_WORKER / 2) // _AUTO_CPUS_PER_WORKER), _AUTO_MAX_JOBS]
    if mem_bytes is not None:
        bounds.append(int(mem_bytes // (_AUTO_GIB_PER_WORKER * 2 ** 30)))
    return max(1, min(bounds))


def _affinity_cpus() -> int:
    """CPUs this process may run on; the host count when affinity is unavailable."""
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 1


def _read_small(path: Path) -> str | None:
    """Bounded read-only text read; None when the file is absent or unreadable."""
    try:
        with open(path, "r", encoding="ascii", errors="replace") as fh:
            return fh.read(_AUTO_READ_LIMIT)
    except OSError:
        return None


def _cgroup_cpu_quota(root: str) -> float | None:
    """Container CPU quota in CPUs, None when unlimited or no cgroup file exists."""
    cgroup = Path(root) / "sys" / "fs" / "cgroup"
    text = _read_small(cgroup / "cpu.max")
    if text is not None:
        parts = text.split()
        if parts[0] == "max":
            return None
        quota, period = int(parts[0]), int(parts[1])
    else:
        quota_text = _read_small(cgroup / "cpu" / "cpu.cfs_quota_us")
        period_text = _read_small(cgroup / "cpu" / "cpu.cfs_period_us")
        if quota_text is None or period_text is None:
            return None
        quota, period = int(quota_text.strip()), int(period_text.strip())
        if quota == -1:
            return None
    if quota <= 0 or period <= 0:
        raise ValueError(f"bad cpu quota {quota}/{period}")
    return quota / period


def _effective_cpus(root: str = "/") -> float:
    """The container's real CPU limit: min(cgroup quota, affinity). Never raises."""
    try:
        visible = float(_affinity_cpus())
    except Exception:
        visible = 1.0
    try:
        quota = _cgroup_cpu_quota(root)
    except Exception:
        quota = None
    return min(quota, visible) if quota is not None else visible


def _effective_mem_bytes(root: str = "/") -> int | None:
    """min(cgroup memory limit, MemTotal); None when nothing is readable. Never raises."""
    cgroup = Path(root) / "sys" / "fs" / "cgroup"
    limit = None
    try:
        text = _read_small(cgroup / "memory.max")
        if text is not None:
            if text.strip() != "max":
                limit = int(text.strip())
        else:
            text = _read_small(cgroup / "memory" / "memory.limit_in_bytes")
            if text is not None and int(text.strip()) < 2 ** 60:
                limit = int(text.strip())
    except Exception:
        limit = None
    total = None
    try:
        text = _read_small(Path(root) / "proc" / "meminfo")
        for line in (text or "").splitlines():
            if line.startswith("MemTotal:"):
                total = int(line.split()[1]) * 1024
                break
    except Exception:
        total = None
    known = [v for v in (limit, total) if v is not None and v > 0]
    return min(known) if known else None


def _jobs_count(value: str) -> int | str:
    if value.strip().lower() == "auto":
        return "auto"
    try:
        jobs = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("--jobs must be an integer in 1..16 or auto") from None
    if not 1 <= jobs <= 16:
        raise argparse.ArgumentTypeError("--jobs must be an integer in 1..16 or auto")
    return jobs


def main() -> int:
    ap = argparse.ArgumentParser(description="Leaf web demo full gate runner")
    ap.add_argument("--list", action="store_true", help="print the suite catalog; execute nothing")
    ap.add_argument("--plan-needs", action="store_true",
                    help="print one leaf.ci.plan-needs.v1 JSON line naming whether this "
                         "exact selection needs PostgreSQL or Chromium; execute nothing")
    ap.add_argument("--early-feedback", action="store_true",
                    help="collect source-only cheap checks before heavy suites; no cheap retries")
    ap.add_argument("--before-heavy-command", nargs=argparse.REMAINDER,
                    help="trusted caller argv for heavy prerequisites, after early GREEN")
    ap.add_argument("--catalog-root", default=None, metavar="DIR",
                    help="checkout root used to normalize --list declarations")
    ap.add_argument("--tier-file", default=None, metavar="PATH",
                    help="opt-in PR tier policy; missing, invalid or disabled preserves existing selection")
    ap.add_argument("--fail-fast", action="store_true",
                    help="stop at the first failing gate (default: run all). With "
                         "--jobs > 1, stop dispatching new suites and wait for "
                         "in-flight suites; do not kill running children.")
    ap.add_argument("--jobs", type=_jobs_count, default=1, metavar="N",
                    help="run suites with N worker threads (1..16 or auto, default 1). "
                         "auto sizes N from the container's CPU quota and memory "
                         "(2 vCPU and 3 GiB per worker, max 16). "
                         "Shared-state suites stay in one sequential group; "
                         "1 uses the original serial path with no threads.")
    ap.add_argument("--continue", dest="cont", action="store_true",
                    help="run every gate even if one fails (this is the default)")
    ap.add_argument("--only", action="append", default=None, metavar="SUBSTR",
                    help="only run suites whose id contains SUBSTR. REPEATABLE: each "
                         "occurrence adds to a union, so `--only a --only b` runs every "
                         "suite matching a OR b. Exits 2 if any SUBSTR matches no suite, "
                         "so a typo can never silently shrink the run.")
    ap.add_argument("--retry", type=int, default=1,
                    help="re-run a FAILED suite up to N more times before calling it "
                         "red (default 1). These suites boot real servers and can flake "
                         "under load; a flake that passes on retry is annotated, not "
                         "masked. Use --retry 0 to capture raw first-attempt results.")
    ap.add_argument("--log-dir", default=None,
                    help="directory for per-suite logs (default: C:/tmp/leaf-web-demo-gates)")
    ap.add_argument("--read-audit", default=None, metavar="DIR",
                    help="opt-in pytest read audit directory; unsupported suites are recorded in unaudited.jsonl")
    ap.add_argument("--shard-count", type=int, default=1, metavar="N",
                    help="partition the catalog into N deterministic shards and run "
                         "only one of them (see --shard-index). Suites inside a shard "
                         "run serially unless --jobs > 1; sharding changes WHICH suites "
                         "this invocation runs, never how any suite runs.")
    ap.add_argument("--shard-index", type=int, default=None, metavar="I",
                    help="0-based shard to run; required when --shard-count > 1. "
                         "With --only, consumes a trusted selected shard plan.")
    ap.add_argument("--selected-shard-plan", default=None, metavar="PATH",
                    help="frozen trusted partition of the original --only union; "
                         "requires explicit --shard-count and --shard-index")
    ap.add_argument("--result-json", default=None, metavar="PATH",
                    help="write this run's machine-readable outcome (catalog "
                         "fingerprint, per-suite verdicts, executed counts) for "
                         "--verify-shard-results to consume.")
    ap.add_argument("--verify-shard-results", default=None, metavar="DIR",
                    help="fan-in mode: read every shard result JSON under DIR "
                         "(recursively), recompute the partition from THIS checkout, "
                         "and exit 0 only when every shard ran exactly its slice of "
                         "the exact same catalog and every suite passed. Runs nothing.")
    ap.add_argument("--emit-proof", default=None, metavar="PATH",
                    help="with --verify-shard-results only: after the fan-in PROVES "
                         "the gate, write a tree-bound proof document (git tree hash "
                         "+ catalog fingerprint) to PATH. Emission is refused, never "
                         "fabricated, on a dirty or non-git checkout; a refusal does "
                         "not change the verify exit code.")
    ap.add_argument("--prior-proofs-dir", default=None, metavar="DIR",
                    help="with --verify-shard-results only: a directory of "
                         "previously-fetched gate-proof.json documents (the "
                         "newest by file mtime wins) the fan-in may cite as the "
                         "lockfile-transitivity ancestor for an UNAVAILABLE "
                         "npm-audit suite -- never trusted for anything else. "
                         "Optional; omitting it means an UNAVAILABLE suite "
                         "always fails the fan-in (fail closed).")
    ap.add_argument("--verify-gate-proof", default=None, metavar="FILE",
                    help="proof-check mode (with --expect-tree): exit 0 only when "
                         "FILE is a tree-bound gate proof for exactly that tree and "
                         "this checkout's exact catalog. Runs nothing. Provenance of "
                         "the file is the CALLER's job (GitHub artifact metadata).")
    ap.add_argument("--expect-tree", default=None, metavar="TREEHEX",
                    help="the 40-hex git tree id --verify-gate-proof must find in "
                         "the proof document.")
    ap.add_argument("--allow-device-verdict", action="store_true",
                    help="allow a selected or full device-verdict proof in proof-check mode")
    args = ap.parse_args()

    if args.allow_device_verdict and not args.verify_gate_proof:
        ap.error("--allow-device-verdict requires --verify-gate-proof")

    if args.before_heavy_command is not None and not args.early_feedback:
        ap.error("--before-heavy-command requires --early-feedback")
    if args.before_heavy_command == []:
        ap.error("--before-heavy-command requires nonempty argv")

    if args.selected_shard_plan is not None:
        explicit_count = any(arg == "--shard-count" or arg.startswith("--shard-count=")
                             for arg in sys.argv[1:])
        if (not args.only or not all(args.only) or not explicit_count
                or args.shard_index is None or args.list or args.tier_file is not None
                or args.verify_shard_results or args.verify_gate_proof or args.expect_tree
                or args.emit_proof or args.prior_proofs_dir):
            print("--selected-shard-plan requires nonempty --only and explicit shard "
                  "coordinates, and cannot combine with list, tier or proof modes")
            return 2

    if args.plan_needs and (args.list or args.verify_shard_results or args.verify_gate_proof
                            or args.emit_proof or args.result_json or args.before_heavy_command):
        ap.error("--plan-needs prints a plan only; it combines with selection flags alone")

    if args.list:
        try:
            document = selection_catalog(Path(args.catalog_root) if args.catalog_root else REPO)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(document, sort_keys=True, separators=(",", ":")))
        return 0
    if args.catalog_root:
        ap.error("--catalog-root requires --list")

    tier = load_pr_tier(args.tier_file) if args.tier_file else None
    if tier is not None and (args.only or args.verify_shard_results or args.verify_gate_proof
                             or args.expect_tree or args.emit_proof):
        print("mode=tier cannot combine with --only or proof/fan-in modes")
        return 2

    if args.jobs == "auto":
        cpus = _effective_cpus()
        mem_bytes = _effective_mem_bytes()
        args.jobs = resolve_auto_jobs(cpus, mem_bytes)
        mem_gib = "unknown" if mem_bytes is None else f"{mem_bytes / 2 ** 30:.1f}"
        mode_label = " mode=tier" if tier is not None else ""
        print(f"jobs=auto resolved to {args.jobs} (cpus={cpus:.1f} mem_gib={mem_gib}){mode_label}")

    if args.verify_gate_proof or args.expect_tree:
        if not (args.verify_gate_proof and args.expect_tree):
            print("--verify-gate-proof and --expect-tree must be used together")
            return 2
        if (args.only or args.result_json or args.shard_count != 1
                or args.shard_index is not None or args.verify_shard_results
                or args.emit_proof):
            print("--verify-gate-proof is a proof-check mode and takes no other "
                  "mode or run flags")
            return 2
        return verify_gate_proof(Path(args.verify_gate_proof), args.expect_tree,
                                 allow_device_verdict=args.allow_device_verdict)

    if args.emit_proof and not args.verify_shard_results:
        print("--emit-proof requires --verify-shard-results: the proof is the "
              "fan-in's verified verdict, never a standalone claim")
        return 2

    if args.prior_proofs_dir and not args.verify_shard_results:
        print("--prior-proofs-dir requires --verify-shard-results")
        return 2

    if args.verify_shard_results:
        if (args.only or args.result_json or args.shard_count != 1
                or args.shard_index is not None):
            print("--verify-shard-results is a fan-in mode and takes no run flags "
                  "(--only/--shard-count/--shard-index/--result-json)")
            return 2
        results_dir = Path(args.verify_shard_results)
        prior_dir = Path(args.prior_proofs_dir) if args.prior_proofs_dir else None
        rc = verify_shard_results(results_dir, prior_proofs_dir=prior_dir)
        if args.emit_proof:
            if rc == 0:
                suites = build_suites()
                problem = emit_gate_proof(
                    Path(args.emit_proof),
                    fingerprint=catalog_fingerprint(suites), total=len(suites),
                    suite_statuses=_shard_suite_statuses(results_dir))
                if problem:
                    print(f"gate proof NOT emitted ({problem}); the verdict "
                          f"above stands — the next identical-tree build just "
                          f"runs the full gate")
                else:
                    print(f"gate proof emitted -> {args.emit_proof}")
            else:
                print("gate proof NOT emitted: the fan-in did not prove the gate")
        return rc

    if args.shard_count < 1:
        print(f"--shard-count must be >= 1 (got {args.shard_count})")
        return 2
    if args.shard_count > 1 and args.shard_index is None:
        print(f"--shard-count {args.shard_count} needs --shard-index (0..{args.shard_count - 1})")
        return 2
    if args.shard_index is not None:
        if not (0 <= args.shard_index < args.shard_count):
            print(f"--shard-index {args.shard_index} outside 0..{args.shard_count - 1}")
            return 2

    default_logroot = Path("C:/tmp") if Path("C:/tmp").exists() else Path.cwd()
    log_dir = Path(args.log_dir) if args.log_dir else (default_logroot / "leaf-web-demo-gates")
    if not args.plan_needs:
        log_dir.mkdir(parents=True, exist_ok=True)

    suites = build_suites()
    # Before selection, not after: a duplicate breaks the catalog itself, so it
    # is still a broken run when `--only` happens to filter the duplicate away.
    # The `N of M` denominator the scoreboard echoes is already wrong.
    dupes = duplicate_suite_ids(suites)
    if dupes:
        for sid in dupes:
            print(f"suite id registered more than once: {sid!r}")
        print("nothing ran: every suite id must be unique. Remove the duplicate "
              "registration in build_suites().")
        return 2
    total = len(suites)
    # Over the FULL catalog, before any selection: every shard of one run must
    # report the same fingerprint, whatever slice it ran.
    fingerprint = catalog_fingerprint(suites)
    only: List[str] = args.only or []
    selection = describe_selection(only)
    if tier is not None:
        suites = select_pr_tier(suites, tier)
        if args.shard_index is not None:
            tier_suites = suites
            partition = partition_pr_tier_suites(suites, args.shard_count)[args.shard_index]
            try:
                local_ids = pr_tier_closure({s.id for s in partition}, {s.id for s in tier_suites},
                                           tier.get("prerequisites"))
                suites = [s for s in tier_suites if s.id in local_ids]
            except ValueError as exc:
                print(f"INFO: mode=tier using all tier suites on this shard ({exc})")
        for suite in suites:
            suite.pr_tier_mode = "tier"
        selection = f"mode=tier --tier-file {args.tier_file}  -> {len(suites)} of {total} suites"
        if args.shard_index is not None:
            selection += f" --shard-count {args.shard_count} --shard-index {args.shard_index}"
    elif only:
        suites, dead = select_suites(suites, only)
        if dead:
            for pattern in dead:
                print(f"no suites match --only {pattern!r}")
            print(f"nothing ran: every --only substring must match at least one "
                  f"suite. Selection was: {selection}")
            return 2
        selection += f"  -> {len(suites)} of {total} suites"
        if args.shard_index is not None:
            try:
                if args.selected_shard_plan is None:
                    raise ValueError("no trusted selected shard plan supplied")
                suites = selected_shard_suites(suites, args.selected_shard_plan,
                                               args.shard_count, args.shard_index)
            except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
                print(f"WARNING: selected partition unavailable ({exc}); "
                      "conservative fallback runs original complete selection on shard 0")
                if args.shard_index != 0:
                    print("FATAL: refusing a missing-slice GREEN on nonzero selected shard")
                    return 2
            selection += (f" --shard-count {args.shard_count} --shard-index {args.shard_index}"
                          f" -> {len(suites)} local suites")
    elif args.shard_index is not None:
        suites = partition_suites(suites, args.shard_count)[args.shard_index]
        selection = (f"--shard-count {args.shard_count} "
                     f"--shard-index {args.shard_index}"
                     f"  -> {len(suites)} of {total} suites")

    if args.read_audit is not None:
        for suite in suites:
            suite.read_audit_dir = Path(args.read_audit)

    if args.plan_needs:
        # Read-only: the same selection the gate would run, and nothing else.
        print(json.dumps(plan_needs(suites), sort_keys=True, separators=(",", ":")))
        return 0

    mode_label = " mode=tier" if tier is not None else ""
    print(f"leaf-web-demo gate runner -- {len(suites)} suites, "
          f"separate processes, logs -> {log_dir}{mode_label}")
    print(f"  selection: {selection}")

    # Before any suite: some suites migrate the schema in their own fixtures
    # and others assume it, so without this a shard's verdict depended on
    # suite order. A failed migration fails the run; no suite starts.
    problem = migrate_gate_database(suites)
    if problem:
        print(f"FAIL: {problem}")
        print("nothing ran: the gate database could not be migrated, and no "
              "suite may run against a half-migrated schema.")
        return 1
    # The migrated database is now the template for the slot pool (WEB-P1-2).
    if any((s.db_gated or s.uses_database) and not s.db_deferred for s in suites):
        _PG_SLOT_DSNS[:] = provision_pg_slots(
            resolve_pg_slot_count(args.jobs, _effective_mem_bytes()))

    # Preserve the operator's authored_tools.json: the nl-router gate resets it to
    # clean (gitignored runtime pollution otherwise flakes NL routing), but we
    # restore the original after the whole run so nothing is destroyed as a side
    # effect. Captured only when a suite will actually touch it.
    will_reset = any(s.reset_authored for s in suites)
    orig_authored = (AUTHORED_TOOLS.read_bytes()
                     if (will_reset and AUTHORED_TOOLS.exists()) else None)
    authored_existed = AUTHORED_TOOLS.exists()

    results: List[Result] = []
    attempts_by_id: dict = {}
    wall0 = time.perf_counter()
    prerequisite_failure = 0
    phased = args.jobs > 1 or args.early_feedback or any(s.id in _SERVICE_SMOKE_SUITES for s in suites)
    try:
      if phased:
        results, attempts_by_id = run_suites_parallel(
            suites, log_dir, args.jobs, args.retry, args.fail_fast,
            early_feedback=args.early_feedback,
            before_heavy_command=args.before_heavy_command,
            web_family_required=selected_web_family_required(suites),
            browser_required=(shard_needs_browser(suites) if args.before_heavy_command else True))
      for suite in suites if not phased else ():
        print(f"  ... {suite.id:<22} ", end="", flush=True)
        res = run_suite_guarded(suite, log_dir, attempt=1)
        record_attempt(res, log_dir, 1)
        attempts = res.attempts
        retries = 0
        # Retry a FAILED integration suite (these boot real servers -> load
        # flakes), including spawn failures — a child that never started is
        # retried exactly like a red one.
        while (res.status == "FAIL" and not res.queued_exhausted and retries < args.retry):
            retries += 1
            prev_secs = res.seconds
            prev_note = res.note
            prev_queued = res.queued_seconds
            prev_budget = res.queued_budget_used
            retry_options = ({"reporting_disabled": True} if "reporter_startup_failure" in
                             res.test_report.get("test_report_incomplete_reasons", []) else {})
            if prev_budget:
                retry_options["queued_budget_s"] = max(0.0, QUEUED_BUDGET_S - prev_budget)
            res = run_suite_guarded(suite, log_dir, attempt=attempts + 1, **retry_options)
            record_attempt(res, log_dir, attempts + 1)
            attempts += res.attempts
            res.seconds += prev_secs  # cumulative time spent on this row
            res.queued_seconds += prev_queued
            res.queued_budget_used += prev_budget
            if res.status == "PASS":
                res.note = (f"flaked; passed on attempt {retries + 1}/{args.retry + 1}"
                            + (f" (prev: {prev_note})" if prev_note else "")
                            + (f" ({res.note})" if res.note else ""))
        if res.status == "FAIL" and retries > 0 and not res.queued_exhausted:
            res.note = (f"FAIL after {attempts} attempts"
                        + (f" ({res.note})" if res.note else ""))
        attempts_by_id[suite.id] = attempts
        results.append(res)
        tail = f"{res.got:>4}  {res.seconds:5.1f}s"
        if res.note:
            tail += f"  {res.note}"
        # Width 11, not 4: UNAVAILABLE (11 chars) previously just overran a
        # 4-wide field with no padding, misaligning every row after it
        # (round-1 nit 4) — PASS/FAIL/SKIP still fit inside 11 with room.
        print(f"{res.status:<11} {tail}")
        if res.status == "FAIL" and args.fail_fast:
            print(f"  --fail-fast: stopping after {suite.id}")
            break
    except HeavyPrerequisitesFailed as exc:
        prerequisite_failure = exc.status
        results = [exc.completed[s.id][0] for s in suites if s.id in exc.completed]
        attempts_by_id = {sid: item[1] for sid, item in exc.completed.items()}
        print(f"FAIL: {exc}; required suites remain unexecuted", flush=True)
    finally:
        # Restore authored_tools.json to the operator's pre-run content (or remove
        # it if it did not exist before) so the gate run leaves no side effect.
        if orig_authored is not None:
            AUTHORED_TOOLS.write_bytes(orig_authored)
        elif will_reset and not authored_existed:
            AUTHORED_TOOLS.unlink(missing_ok=True)

    wall = time.perf_counter() - wall0
    print_scoreboard(results, log_dir, wall, selection)

    if args.result_json:
        write_result_json(
            args.result_json, fingerprint=fingerprint, total=total,
            shard_count=args.shard_count,
            shard_index=args.shard_index if args.shard_index is not None else 0,
            selection=selection, suites=suites, results=results,
            attempts_by_id=attempts_by_id, wall=wall,
            execution_failure=bool(prerequisite_failure),
            **({"mode": "tier"} if tier is not None else
               {"mode": "selected"} if only else {}))

    # EXIT 0 iff every non-skipped gate passed.
    any_fail = any(r.status == "FAIL" or
                   (r.suite.id in _SERVICE_SMOKE_SUITES and r.status != "PASS") for r in results)
    return 1 if any_fail or prerequisite_failure else 0


if __name__ == "__main__":
    sys.exit(main())
