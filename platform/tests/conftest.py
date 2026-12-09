"""Test harness for the platform package.

THE stdlib-`platform` shadow fix (verified empirically; see platform/README.md):
this directory tree contains a package named ``platform/`` which shadows Python's
stdlib ``platform`` module whenever the repo root is on ``sys.path``. This conftest:

  1. Evicts any shadowing ``platform`` entries from sys.path and sys.modules and
     re-resolves the genuine stdlib ``platform`` module — so ``import platform``
     inside the test process returns the stdlib (verified by test_store_guard).
  2. Registers the package under the NON-colliding alias ``leaf_platform`` (loaded
     straight from its directory), which every test imports via.

There is deliberately NO ``platform/tests/__init__.py``: with it present, pytest
imports the tests as a subpackage of ``platform`` and collides with the cached
stdlib module (`'platform' is not a package`). Omitting it keeps the tests as
top-level modules. This is the single sanctioned deviation from the file list.

DB: reads DATABASE_URL (env or platform/.env.local), applies migration 0001 once
per session, and hands out fresh-UUID orgs per test (so tests are mutually isolated
by org scoping — no global truncation, sibling-safe on a shared branch).
"""
from contextlib import contextmanager
from dataclasses import dataclass
import importlib.util
import os
import pathlib
import sys
from typing import Any, Callable, Iterator, Mapping, Sequence
from urllib.parse import urlencode, urlsplit, urlunsplit
from uuid import uuid4

import pytest

os.environ.setdefault("LEAF_UPLOAD_IMPORT_MUTATIONS_ENABLED", "1")

_TESTS_DIR = pathlib.Path(__file__).resolve().parent
_PKG_DIR = _TESTS_DIR.parent            # .../platform
_REPO_ROOT = _PKG_DIR.parent            # .../leaf-web-demo


def _abs(p: str) -> str:
    return os.path.abspath(p or ".")


# --- 1. defend the stdlib `platform` module --------------------------------- #
# `python -m pytest` puts the repo root (CWD) on sys.path where platform/ shadows
# the stdlib; the console `pytest` script does not. Handle both.
sys.path[:] = [p for p in sys.path if _abs(p) != str(_REPO_ROOT)]
_cur = sys.modules.get("platform")
if _cur is not None and str(getattr(_cur, "__file__", "") or "").startswith(str(_PKG_DIR)):
    del sys.modules["platform"]
import platform as _stdlib_platform  # noqa: E402,F401  re-resolves to the stdlib

# --- 2. expose the package under a non-colliding alias ---------------------- #
if "leaf_platform" not in sys.modules:
    _spec = importlib.util.spec_from_file_location(
        "leaf_platform",
        _PKG_DIR / "__init__.py",
        submodule_search_locations=[str(_PKG_DIR)],
    )
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules["leaf_platform"] = _mod
    _spec.loader.exec_module(_mod)

_DB_CONFIGURED = bool(os.environ.get("DATABASE_URL") or (_PKG_DIR / ".env.local").exists())
if _DB_CONFIGURED:
    from leaf_platform import db as _db  # noqa: E402
    from leaf_platform import store as _store  # noqa: E402


def pytest_ignore_collect(collection_path, config):
    """Keep dependency-free static checks runnable on a clean checkout.

    The existing integration suite intentionally imports psycopg and needs a
    PostgreSQL URL.  Without either, avoid importing it at collection time while
    preserving the ``*_static.py`` proof modules.  Those either load their
    targets by file path (ledger, hashing, replay, evidence, db_readiness) or
    import ``leaf_platform.db`` for its source-level constants and pure
    helpers (db_primitives, db_schema_proof, overlay_store).  Those two
    groupings together account for all eight files in the suite.  The second
    grouping does pull in ``psycopg`` at import time, so "static" here means
    *needs no DATABASE_URL and opens no connection*, not *imports nothing
    DB-shaped*.  Either way they are exactly the tests that must run
    everywhere.
    """
    path = pathlib.Path(str(collection_path))
    if not _DB_CONFIGURED and path.parent == _TESTS_DIR \
            and not path.name.endswith("_static.py"):
        return True
    return False


@pytest.fixture(scope="session", autouse=True)
def _migrate(request):
    """Apply every idempotent platform migration once per PostgreSQL session.

    Static-only runs (the platform-static gate) must stay DB-free even when a
    DATABASE_URL happens to be configured: an unreachable DB would otherwise
    fail the dependency-free *_static.py proofs at migration time. So migrate
    only when at least one collected test lives outside the *_static.py modules.
    """
    needs_db = _DB_CONFIGURED and any(
        not item.path.name.endswith("_static.py") for item in request.session.items
    )
    if not needs_db:
        yield
        return
    original_configure = _db._configure

    def _test_configure(conn):
        original_configure(conn)
        # Skip per-COMMIT WAL fsync on ephemeral test databases; transaction
        # atomicity, isolation, constraints, and cross-connection visibility are unchanged.
        conn.execute("SET synchronous_commit = off")
        if not conn.autocommit:
            conn.commit()

    _db._configure = _test_configure
    _db.reset_pool()
    _db.apply_migration()
    try:
        yield
    finally:
        _db.reset_pool()
        _db._configure = original_configure


@pytest.fixture
def make_org():
    """Factory: create a fresh org (unique UUID) so tests don't collide on shared data."""
    if not _DB_CONFIGURED:
        pytest.skip("PostgreSQL integration test requires DATABASE_URL")
    created = []

    def _make(name="Test Org", tier="hosted_starter"):
        org = _store.create_org(name=name, tier=tier)
        created.append(org)
        return org

    return _make


@pytest.fixture(scope="session")
def _platform_app():
    """A minimal app that mounts ONLY the platform router, built once per session.

    This also demonstrates the documented one-line integration mount.
    """
    from fastapi import FastAPI

    from leaf_platform.api import router

    app = FastAPI()
    app.include_router(router)
    return app


@pytest.fixture
def client(_platform_app):
    """A fresh TestClient (independent cookies/state) per test over the module app."""
    from fastapi.testclient import TestClient

    try:
        yield TestClient(_platform_app)
    finally:
        # Each test starts like a fresh app even if a fixture aborted before
        # removing its dependency override.
        _platform_app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# Canonical fast PostgreSQL schema + dynamic seed-preserving TRUNCATE helpers
# --------------------------------------------------------------------------- #
def _quote_pg_ident(ident: str) -> str:
    if not ident or "\x00" in ident:
        raise ValueError(f"invalid PostgreSQL identifier: {ident!r}")
    return '"' + ident.replace('"', '""') + '"'


def pg_schema_url(database_url: str, schema: str) -> str:
    """Return `database_url` scoped to `schema` via `-csearch_path=<schema>`."""
    parts = urlsplit(database_url)
    options = urlencode({"options": "-csearch_path=" + schema})
    query = parts.query + "&" + options if parts.query else options
    return urlunsplit(parts._replace(query=query))


def discover_truncatable_tables(conn: Any, schema: str) -> tuple[str, ...]:
    """Return every table in `schema` that is empty after migrations.

    Tables seeded with initial rows by migrations are dynamically excluded so
    per-test `TRUNCATE ... RESTART IDENTITY CASCADE` preserves seed data.
    """
    rows = conn.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = %s ORDER BY tablename",
        (schema,),
    ).fetchall()
    all_tables = [
        row["tablename"] if isinstance(row, Mapping) else row[0]
        for row in rows
    ]
    q_schema = _quote_pg_ident(schema)
    truncatable: list[str] = []
    for table in all_tables:
        q_table = _quote_pg_ident(table)
        has_seed_row = conn.execute(
            f"SELECT 1 FROM {q_schema}.{q_table} LIMIT 1"
        ).fetchone()
        if has_seed_row is None:
            truncatable.append(table)
    return tuple(truncatable)


def truncate_schema_tables(conn: Any, schema: str, tables: Sequence[str]) -> int:
    """Truncate `tables` inside `schema` in one statement, resetting identities."""
    if not tables:
        return 0
    q_schema = _quote_pg_ident(schema)
    targets = ", ".join(f"{q_schema}.{_quote_pg_ident(t)}" for t in tables)
    conn.execute(f"TRUNCATE {targets} RESTART IDENTITY CASCADE")
    if not getattr(conn, "autocommit", False):
        conn.commit()
    return len(tables)


@dataclass(frozen=True)
class IsolatedPgSchema:
    """Handle for a module-scoped migrated PostgreSQL schema with fast TRUNCATE reset."""

    schema: str
    schema_url: str
    base_url: str
    truncate_tables: tuple[str, ...]
    connect: Callable[[], Any]

    def truncate(self) -> int:
        """Reset all non-seeded tables in this schema for the next test."""
        if not self.truncate_tables:
            return 0
        with self.connect() as conn:
            return truncate_schema_tables(conn, self.schema, self.truncate_tables)


@contextmanager
def isolated_pg_schema(
    base_url: str,
    *,
    prefix: str = "leaf_test_",
    migrations_dir: pathlib.Path | None = None,
    translate_sql: Callable[[str, str, str], str] | None = None,
    drop_roles: Sequence[str] = (),
    synchronous_commit_off: bool = True,
) -> Iterator[IsolatedPgSchema]:
    """Create and migrate one private PG schema once; reset per test via `.truncate()`.

    Prefer wrapping this in a `@pytest.fixture(scope="module")` instead of creating
    schemas or calling `db.reset_pool()` inside per-test functions.
    """
    import psycopg
    from psycopg.rows import dict_row

    schema = f"{prefix}{uuid4().hex}"
    q_schema = _quote_pg_ident(schema)
    schema_dsn = pg_schema_url(base_url, schema)
    mig_dir = migrations_dir or (_PKG_DIR / "migrations")

    with psycopg.connect(base_url, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {q_schema}")

    def connect():
        conn = psycopg.connect(base_url, row_factory=dict_row)
        conn.execute(f"SET search_path TO {q_schema}")
        if synchronous_commit_off:
            conn.execute("SET synchronous_commit = off")
        conn.commit()
        return conn

    try:
        files = sorted(mig_dir.glob("[0-9][0-9][0-9][0-9]_*.sql"))
        if not files:
            raise AssertionError(f"no shipped migrations found under {mig_dir}")
        rendered = [
            translate_sql(m.name, m.read_text(encoding="utf-8"), schema)
            if translate_sql is not None
            else m.read_text(encoding="utf-8")
            for m in files
        ]
        with connect() as conn:
            conn.execute("\n;\n".join(rendered), prepare=False)
            conn.commit()
            truncate_tables = discover_truncatable_tables(conn, schema)
        yield IsolatedPgSchema(
            schema=schema,
            schema_url=schema_dsn,
            base_url=base_url,
            truncate_tables=truncate_tables,
            connect=connect,
        )
    finally:
        with psycopg.connect(base_url, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA {q_schema} CASCADE")
            for role in drop_roles:
                conn.execute(f"DROP ROLE IF EXISTS {_quote_pg_ident(role)}")


@pytest.fixture(scope="module")
def pg_isolated_schema() -> Iterator[IsolatedPgSchema]:
    """Canonical module-scoped migrated PostgreSQL schema fixture."""
    base_url = os.environ.get("DATABASE_URL", "").strip()
    if not base_url:
        pytest.skip("PostgreSQL integration test requires DATABASE_URL")
    with isolated_pg_schema(base_url) as state:
        yield state


@pytest.fixture
def pg_clean_schema(pg_isolated_schema: IsolatedPgSchema) -> IsolatedPgSchema:
    """Per-test TRUNCATE reset over the shared module-scoped PostgreSQL schema."""
    pg_isolated_schema.truncate()
    return pg_isolated_schema


# --------------------------------------------------------------------------- #
# @pytest.mark.slow_budget marker + opt-in LEAF_TEST_BUDGET_S duration check
# --------------------------------------------------------------------------- #
def parse_test_budget_seconds(env: Mapping[str, str] | None = None) -> float | None:
    """Return positive per-test budget in seconds when LEAF_TEST_BUDGET_S is set."""
    source = os.environ if env is None else env
    raw = source.get("LEAF_TEST_BUDGET_S", "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    return val if val > 0 else None


def item_in_budget_scope(
    item_path: str | pathlib.Path,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Optional PR-diff file filter via LEAF_TEST_BUDGET_FILES (comma-separated)."""
    source = os.environ if env is None else env
    raw = source.get("LEAF_TEST_BUDGET_FILES", "").strip()
    if not raw:
        return True
    entries = [
        part.strip().replace("\\", "/").lstrip("./")
        for part in raw.replace("\n", ",").split(",")
        if part.strip()
    ]
    if not entries:
        return True
    norm = str(item_path).replace("\\", "/")
    return any(
        norm == entry or norm.endswith("/" + entry) or norm.rsplit("/", 1)[-1] == entry
        for entry in entries
    )


def effective_test_budget_s(item: Any, default_budget_s: float) -> float | None:
    """Resolve effective per-test budget, honoring `@pytest.mark.slow_budget`."""
    marker = item.get_closest_marker("slow_budget")
    if marker is None:
        return default_budget_s
    custom = marker.kwargs.get("seconds")
    if custom is None and marker.args and isinstance(marker.args[0], (int, float)) and not isinstance(marker.args[0], bool):
        custom = marker.args[0]
    if custom is None:
        return None
    val = float(custom)
    return val if val > 0 else None


def pytest_configure(config: Any) -> None:
    config.addinivalue_line(
        "markers",
        "slow_budget(seconds=None, reason=''): exempt a test (or set a custom "
        "cap) for the opt-in LEAF_TEST_BUDGET_S per-test duration budget check.",
    )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: Any, call: Any):
    outcome = yield
    default_budget_s = parse_test_budget_seconds()
    if default_budget_s is None:
        return
    report = outcome.get_result()
    if report.when != "call" or not report.passed:
        return
    item_path = getattr(item, "path", None) or getattr(item, "fspath", "")
    if not item_in_budget_scope(item_path):
        return
    budget_s = effective_test_budget_s(item, default_budget_s)
    if budget_s is None:
        return
    if report.duration > budget_s:
        report.outcome = "failed"
        report.longrepr = (
            f"Test duration {report.duration:.3f}s exceeded LEAF_TEST_BUDGET_S "
            f"budget of {budget_s:.3f}s for {item.nodeid}. "
            "Optimize the test or mark it with "
            '@pytest.mark.slow_budget(reason="...") / '
            "@pytest.mark.slow_budget(seconds=..., reason=...)."
        )
