"""Global test-process isolation for import-time SQLite defaults.

Several application modules bind their database path when first imported.
Pytest imports test modules during collection, so a broad suite can import the
application before a module-specific ``setdefault`` runs. Route those defaults
to one fresh session directory before collection can touch the real developer
databases.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence
from urllib.parse import urlencode, urlsplit, urlunsplit
from uuid import uuid4

import pytest


_REPO_ROOT = Path(__file__).resolve().parents[2]
_TEST_STATE = Path(tempfile.mkdtemp(prefix="leaf-server-pytest-"))
os.environ.setdefault("SESSIONS_DB", str(_TEST_STATE / "sessions.db"))
os.environ.setdefault("JOBS_DB", str(_TEST_STATE / "jobs.db"))
os.environ.setdefault("LEAF_UPLOAD_IMPORT_MUTATIONS_ENABLED", "1")
# app.py starts the guest-purge daemon at import time. It must stay out of the
# shared pytest process because its delayed sweeps otherwise race test stores.
os.environ.setdefault("LEAF_GUEST_PURGE_DISABLED", "1")
os.environ.setdefault("LEAF_CUSTOMIZATION_STAGE_WORKER_DISABLED", "1")


def _jobs_connection_is_closed(conn: sqlite3.Connection) -> bool:
    """True when `conn` is a closed handle. `in_transaction` has no side effects."""
    try:
        conn.in_transaction
    except sqlite3.ProgrammingError:
        return True
    return False


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """Never hand the next test a CLOSED ``jobs._conn``.

    ``jobs._db()`` returns the module singleton whenever it is not None, so a
    dead handle left in ``jobs._conn`` makes every later test that touches the
    job store raise ``sqlite3.ProgrammingError: Cannot operate on a closed
    database``, and the job-reaper daemon spins on the same dead handle every
    interval. Tests own their isolation, not the module's connection: they must
    call ``jobs.reset_connection()``, which closes and clears in one step. This
    is the net for the ones that do not.

    A HOOK, not an autouse fixture. A fixture only finalizes at its own scope,
    so a function-scoped one is already gone by the time a module-, class- or
    session-scoped finalizer runs. This wrapper's post-yield body runs after
    ``teardown_exact`` has popped EVERY finalizer this item triggers, including
    the higher-scoped ones that fire because ``nextitem`` is in another module,
    and including monkeypatch's undo -- which is the step that reinstates a dead
    handle when a test closed ``_conn`` in place before monkeypatching it.

    The clear is reported rather than absorbed: a silent net is how the
    ownership violation in test_da_callback.py survived a green CI.
    """
    yield
    jobs = sys.modules.get("jobs")
    if jobs is None:
        return
    conn = getattr(jobs, "_conn", None)
    if conn is not None and _jobs_connection_is_closed(conn):
        jobs._conn = None
        item.warn(pytest.PytestWarning(
            "teardown left a CLOSED handle in jobs._conn; cleared it so later "
            "tests can rebuild. Use jobs.reset_connection() instead of closing "
            "jobs._conn in place."))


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
    migrations_dir: Path | None = None,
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
    mig_dir = migrations_dir or (_REPO_ROOT / "platform" / "migrations")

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
        pytest.skip("PostgreSQL test requires DATABASE_URL")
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
    item_path: str | Path,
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
