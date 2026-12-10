"""Production annex backfill and sessions --apply contract for
scripts/reconcile_sessions_authority.py.

The production fence is the acceptance surface: every refusal happens before a
store opens, an apply is insert-only and idempotent, a conflict or a source
that moves mid-run aborts with zero writes, and the SQLite source is never
written. Each case runs against a recording stand-in and, with an explicit
DATABASE_URL, against real PostgreSQL.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "reconcile_sessions_authority_annex_production",
    ROOT / "scripts" / "reconcile_sessions_authority.py",
)
assert _SPEC and _SPEC.loader
RECONCILE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(RECONCILE)

DB_SKIP_REASON = "PostgreSQL integration test requires DATABASE_URL"
requires_database = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason=DB_SKIP_REASON)

_COLUMNS = {
    "app_session_checkpoints": (
        "checkpoint_id", "session_id", "tenant_id", "drawing_id",
        "drawing_version", "transcript_seq", "label", "created_at",
    ),
    "app_session_policies": ("session_id", "tenant_id", "policy", "updated_at"),
}
_KEYS = {"app_session_checkpoints": "checkpoint_id", "app_session_policies": "session_id"}
_SELECTORS = ("LEAF_SESSIONS_STORE", "LEAF_SESSION_ANNEX_STORE")


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4()}"


# --------------------------------------------------------------------------- #
# SQLite source
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def _template(tmp_path_factory) -> Path:
    # The app's own bootstrap builds the legacy schema once per module.
    path = tmp_path_factory.mktemp("annex-production") / "sessions.db"
    with RECONCILE._legacy_connection(path) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE session_checkpoints (checkpoint_id TEXT PRIMARY KEY,"
            " session_id TEXT, tenant_id TEXT, drawing_id TEXT, drawing_version TEXT,"
            " transcript_seq INTEGER, label TEXT, created_at REAL)")
        conn.execute(
            "CREATE TABLE session_policies (session_id TEXT PRIMARY KEY,"
            " tenant_id TEXT NOT NULL, policy TEXT NOT NULL, updated_at REAL)")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return path


class Source:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.tenant = _unique("tenant")
        self.session_id = _unique("session")
        self.insert("sessions", {
            "session_id": self.session_id, "tenant_id": self.tenant,
            "drawing_id": _unique("drawing"), "status": "active",
            "created_at": 1754500000.5, "updated_at": 1754500001.5, "last_seq": 0,
        })

    def insert(self, table: str, row: dict) -> dict:
        conn = sqlite3.connect(str(self.path))
        try:
            conn.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})",
                         tuple(row.values()))
            conn.commit()
        finally:
            conn.close()
        return row

    def checkpoint(self, **overrides) -> dict:
        row = dict(zip(_COLUMNS["app_session_checkpoints"], (
            _unique("checkpoint"), self.session_id, self.tenant, "drawing-☀", "007.20",
            2**53 + 1, "unchanged é\nlabel", float.fromhex("0x1.a24c65e000001p+30"))))
        row.update(overrides)
        return self.insert("session_checkpoints", row)

    def policy(self, **overrides) -> dict:
        row = dict(zip(_COLUMNS["app_session_policies"], (
            self.session_id, self.tenant, "studio_direct", float.fromhex("0x1.a24c65e000003p+30"))))
        row.update(overrides)
        return self.insert("session_policies", row)

    def main_bytes(self) -> bytes:
        return self.path.read_bytes()


@pytest.fixture
def source(tmp_path, _template) -> Source:
    path = tmp_path / "state" / "sessions.db"
    path.parent.mkdir()
    shutil.copy2(_template, path)
    return Source(path)


@pytest.fixture
def production_env(monkeypatch, source):
    """The live posture the dual_write card leaves: sessions mirrored, annex legacy."""
    monkeypatch.setenv("SESSIONS_DB", str(source.path))
    monkeypatch.setenv("LEAF_SESSIONS_STORE", "dual_write")
    monkeypatch.delenv("LEAF_SESSION_ANNEX_STORE", raising=False)


# --------------------------------------------------------------------------- #
# PostgreSQL targets
# --------------------------------------------------------------------------- #
class _Result:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.rowcount = len(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class RecordingDb:
    """Transactional stand-in whose catalog answers are the 0029 + 0124 schema.

    Unexpected SQL fails rather than returning an empty response that could
    disguise a missing comparison or write.
    """
    POLICY_CHECK = ("CHECK ((policy = ANY (ARRAY['confirm_all'::text, 'auto_approve_reads'::text,"
                    " 'plan_first'::text, 'studio_direct'::text])))")

    def __init__(self):
        self.rows = {table: {} for table in _COLUMNS}
        self.statements = []
        self.read_only = False
        self.policy_check = self.POLICY_CHECK

    def get_pool(self):
        return self

    @contextmanager
    def connection(self, *, timeout):
        assert 0 < timeout <= 5
        yield self

    @contextmanager
    def transaction(self):
        before = deepcopy(self.rows)
        try:
            yield self
        except Exception:
            self.rows = before
            raise

    def execute(self, sql, params=()):
        sql = " ".join(sql.split())
        self.statements.append(sql)
        if sql.startswith("SET TRANSACTION"):
            self.read_only = "READ ONLY" in sql
            return _Result()
        if sql.startswith(("SET LOCAL", "LOCK TABLE")):
            return _Result()
        if "FROM information_schema.columns" in sql:
            rows = []
            for table, columns in _COLUMNS.items():
                for name in columns:
                    kind = ("double precision" if name in ("created_at", "updated_at")
                            else "bigint" if name == "transcript_seq" else "text")
                    nullable = name in ("drawing_id", "drawing_version", "label", "updated_at")
                    rows.append({"table_name": table, "column_name": name, "data_type": kind,
                                 "is_nullable": "YES" if nullable else "NO"})
            return _Result(rows)
        if "FROM pg_constraint" in sql:
            rows = []
            for table, key in _KEYS.items():
                rows.append({"table_name": table, "contype": "p", "convalidated": True,
                             "definition": f"PRIMARY KEY ({key})", "columns": [key]})
                check = ("CHECK ((transcript_seq >= 0))" if key == "checkpoint_id" else self.policy_check)
                rows.append({"table_name": table, "contype": "c", "convalidated": True,
                             "definition": check,
                             "columns": ["transcript_seq" if key == "checkpoint_id" else "policy"]})
            return _Result(rows)
        if sql.startswith("SELECT current_database()"):
            return _Result([{"database": "test", "schema": "public", "role": "test-role"}])
        match = re.search(r"FROM (app_session_checkpoints|app_session_policies) WHERE", sql)
        if match and "AS bounded_annex" in sql:
            table = match[1]
            found = [self.rows[table][key] for key in params[-1] if key in self.rows[table]]
            return _Result([dict(row, byte_length=1, batch_bytes=4097) for row in found])
        match = re.fullmatch(r"DELETE FROM (app_session_checkpoints|app_session_policies)", sql)
        if match:
            assert not self.read_only, "dry run emitted a delete"
            result = _Result()
            result.rowcount = len(self.rows[match[1]])
            self.rows[match[1]] = {}
            return result
        match = re.match(r"INSERT INTO (app_session_checkpoints|app_session_policies) \(([^)]+)\)", sql)
        if match:
            assert not self.read_only, "dry run emitted a write"
            assert "ON CONFLICT" not in sql and "UPDATE" not in sql
            table, width = match[1], len(_COLUMNS[match[1]])
            for start in range(0, len(params), width):
                row = dict(zip(_COLUMNS[table], params[start:start + width]))
                assert row[_KEYS[table]] not in self.rows[table], "duplicate insert must not be hidden"
                self.rows[table][row[_KEYS[table]]] = row
            return _Result()
        raise AssertionError(f"unexpected annex SQL: {sql}")


@pytest.fixture(params=["recording", pytest.param("postgres", marks=requires_database)])
def target(request, monkeypatch):
    if request.param == "postgres":
        database = RECONCILE._platform_db()
        database.assert_schema_current()
        return database
    database = RecordingDb()
    monkeypatch.setattr(RECONCILE, "_platform_db", lambda: database)
    return database


def _stored(database, table: str, row: dict) -> list[dict]:
    key = _KEYS[table]
    if isinstance(database, RecordingDb):
        found = database.rows[table].get(row[key])
        return [] if found is None else [dict(found)]
    with database.cursor() as cur:
        cur.execute(f"SELECT {','.join(_COLUMNS[table])} FROM {table} WHERE {key} = %s", (row[key],))
        return [dict(found) for found in cur.fetchall()]


def _seed(database, table: str, row: dict) -> None:
    if isinstance(database, RecordingDb):
        database.rows[table][row[_KEYS[table]]] = dict(row)
        return
    with database.transaction() as connection:
        connection.execute(f"INSERT INTO {table} ({','.join(_COLUMNS[table])})"
                           f" VALUES ({','.join('%s' for _ in row)})", tuple(row.values()))


def _forbid_stores(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("a production refusal touched a store")

    for name in ("_platform_db", "_session_store", "_annex_manifests", "reconcile_annex",
                 "reconcile", "default_sqlite_path"):
        monkeypatch.setattr(RECONCILE, name, forbidden)
    monkeypatch.setattr(RECONCILE.sqlite3, "connect", forbidden)


# --------------------------------------------------------------------------- #
# policy vocabulary (the 0124 defect)
# --------------------------------------------------------------------------- #
def test_policy_vocabulary_is_the_apps_and_the_latest_migrations():
    policies = RECONCILE._annex_policies()  # puts server/ on sys.path
    import session_policy

    assert policies == frozenset(session_policy.POLICIES)
    checks = [
        set(re.findall(r"'([^']*)'", match))
        for path in sorted((ROOT / "platform" / "migrations").glob("*.sql"))
        for match in re.findall(r"CHECK \(policy IN \(([^)]*)\)\)", path.read_text(encoding="utf-8"))
    ]
    assert checks and checks[-1] == set(RECONCILE._annex_policies())


def test_a_target_behind_0124_is_refused_not_misread(source, monkeypatch):
    database = RecordingDb()
    database.policy_check = ("CHECK ((policy = ANY (ARRAY['confirm_all'::text,"
                             " 'auto_approve_reads'::text, 'plan_first'::text])))")
    monkeypatch.setattr(RECONCILE, "_platform_db", lambda: database)
    source.checkpoint()
    receipt = RECONCILE.reconcile_annex(sqlite_path=source.path)
    assert not receipt["success"]
    assert receipt["error"] == "annex: PostgreSQL app_session_policies CHECK unavailable"


# --------------------------------------------------------------------------- #
# production refusals: before any store or receipt
# --------------------------------------------------------------------------- #
_GOOD = ["--mode", "backfill", "--scope", "annex", "--production"]


@pytest.mark.parametrize("flags,env,needle", [
    ([], {}, "requires --apply --approval"),
    (["--apply"], {}, "requires --apply --approval"),
    (["--approval", "txn-annex-1"], {}, "requires --apply --approval"),
    (["--apply", "--approval", "Bad Id"], {}, "approval id must match"),
    (["--apply", "--approval", "txn-annex-1"], {"SESSIONS_DB": None}, "SESSIONS_DB is not set"),
    (["--apply", "--approval", "txn-annex-1", "--sqlite", "OTHER"], {}, "not the app's SESSIONS_DB"),
    (["--apply", "--approval", "txn-annex-1"], {"LEAF_SESSIONS_STORE": None}, "must be dual_write"),
    (["--apply", "--approval", "txn-annex-1"], {"LEAF_SESSIONS_STORE": "legacy"}, "must be dual_write"),
    (["--apply", "--approval", "txn-annex-1"], {"LEAF_SESSIONS_STORE": "postgres"}, "must be dual_write"),
    (["--apply", "--approval", "txn-annex-1"], {"LEAF_SESSIONS_STORE": "shadow"}, "must be dual_write"),
    (["--apply", "--approval", "txn-annex-1"], {"LEAF_SESSIONS_STORE": "dual-write"},
     "not a supported store mode"),
    (["--apply", "--approval", "txn-annex-1"], {"LEAF_SESSION_ANNEX_STORE": "dual_write"},
     "LEAF_SESSION_ANNEX_STORE must be legacy"),
    (["--apply", "--approval", "txn-annex-1"], {"LEAF_SESSION_ANNEX_STORE": "postgres"},
     "LEAF_SESSION_ANNEX_STORE must be legacy"),
    (["--apply", "--approval", "txn-annex-1", "--signed-card", "card.json"], {}, "not --signed-card"),
])
def test_production_refuses_before_any_store(source, production_env, monkeypatch, tmp_path, capsys,
                                             flags, env, needle):
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    flags = [str(tmp_path / "other.db") if flag == "OTHER" else flag for flag in flags]
    before = source.main_bytes()
    _forbid_stores(monkeypatch)
    output = tmp_path / "receipt.json"
    assert RECONCILE.main(_GOOD + ["--receipt", str(output)] + flags) == 2
    assert needle in capsys.readouterr().err
    assert not output.exists()
    assert source.main_bytes() == before


@pytest.mark.parametrize("argv", [
    ["--mode", "backfill", "--scope", "sessions", "--production", "--apply"],
    ["--mode", "parity", "--scope", "sessions", "--production"],
    ["--mode", "backfill", "--scope", "annex", "--apply", "--approval", "txn-annex-1"],
])
def test_production_flags_outside_the_annex_fence_refuse(monkeypatch, capsys, argv):
    _forbid_stores(monkeypatch)
    assert RECONCILE.main(argv) == 2
    assert capsys.readouterr().err


# --------------------------------------------------------------------------- #
# production apply
# --------------------------------------------------------------------------- #
def test_production_apply_inserts_once_and_records_the_fence(source, target, production_env, capsys):
    checkpoint = source.checkpoint()
    nullable = source.checkpoint(drawing_id=None, drawing_version=None, label=None)
    policy = source.policy()
    before = source.main_bytes()
    argv = _GOOD + ["--apply", "--approval", "txn-annex-1", "--receipt", "-"]
    assert RECONCILE.main(argv) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["success"] and not receipt["dry_run"], receipt
    assert receipt["production"] is True and receipt["approval"] == "txn-annex-1"
    assert receipt["selectors"] == {"LEAF_SESSIONS_STORE": "dual_write", "LEAF_SESSION_ANNEX_STORE": "legacy"}
    assert receipt["source_stable"] is True
    assert receipt["inserted_total"] == 3
    for table, row in [("app_session_checkpoints", checkpoint), ("app_session_checkpoints", nullable),
                       ("app_session_policies", policy)]:
        assert _stored(target, table, row) == [row]
    assert source.main_bytes() == before
    assert checkpoint["tenant_id"] not in json.dumps(receipt)

    # Idempotent: a re-run compares equal and inserts nothing.
    assert RECONCILE.main(argv) == 0
    again = json.loads(capsys.readouterr().out)
    assert again["success"] and again["inserted_total"] == 0, again
    assert again["source_digest"] == receipt["source_digest"]
    for entry in again["tables"].values():
        assert entry["insert"] == entry["conflict"] == 0 and entry["equal"] >= 1
    assert source.main_bytes() == before


def test_production_apply_under_dual_write_shadow(source, target, production_env, monkeypatch):
    monkeypatch.setenv("LEAF_SESSIONS_STORE", "dual_write_shadow")
    monkeypatch.setenv("LEAF_SESSION_ANNEX_STORE", "legacy")
    checkpoint = source.checkpoint()
    receipt = RECONCILE.reconcile_annex(sqlite_path=source.path, apply=True,
                                        production=True, approval="txn-annex-2")
    assert receipt["success"], receipt
    assert receipt["selectors"]["LEAF_SESSIONS_STORE"] == "dual_write_shadow"
    assert _stored(target, "app_session_checkpoints", checkpoint) == [checkpoint]


def test_production_conflict_aborts_the_whole_run_with_zero_writes(source, target, production_env):
    fresh = source.checkpoint(checkpoint_id=_unique("a-fresh"))
    disagreeing = source.checkpoint(checkpoint_id=_unique("z-conflict"))
    _seed(target, "app_session_checkpoints", dict(disagreeing, label="newer postgres value"))
    before = source.main_bytes()
    receipt = RECONCILE.reconcile_annex(sqlite_path=source.path, apply=True,
                                        production=True, approval="txn-annex-3")
    assert not receipt["success"]
    assert receipt["error"] == "annex: target conflicts; whole transaction aborted; zero writes"
    assert receipt["inserted_total"] == 0
    assert receipt["tables"]["app_session_checkpoints"]["conflict"] == 1
    assert _stored(target, "app_session_checkpoints", fresh) == []
    assert _stored(target, "app_session_checkpoints", disagreeing)[0]["label"] == "newer postgres value"
    assert source.main_bytes() == before


def test_a_source_write_during_the_run_rolls_back(source, target, production_env, monkeypatch):
    first = source.checkpoint(checkpoint_id=_unique("a-first"))
    late = {}
    real = RECONCILE._annex_target_batch

    def write_mid_run(connection, manifest, keys, deadline):
        # A live legacy annex write committing after the snapshot was taken.
        if not late:
            late.update(source.checkpoint(checkpoint_id=_unique("b-late")))
        return real(connection, manifest, keys, deadline)

    monkeypatch.setattr(RECONCILE, "_annex_target_batch", write_mid_run)
    receipt = RECONCILE.reconcile_annex(sqlite_path=source.path, apply=True,
                                        production=True, approval="txn-annex-4")
    assert late
    assert not receipt["success"]
    assert receipt["error"] == "annex: SQLite source changed during the run; transaction rolled back"
    assert receipt["source_stable"] is False and receipt["inserted_total"] == 0
    assert _stored(target, "app_session_checkpoints", first) == []
    assert _stored(target, "app_session_checkpoints", late) == []


def test_production_dry_run_needs_no_fence_and_writes_nothing(source, target, production_env, capsys):
    checkpoint = source.checkpoint()
    before = source.main_bytes()
    assert RECONCILE.main(["--mode", "backfill", "--scope", "annex", "--receipt", "-"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["dry_run"] and receipt["success"] and receipt["inserted_total"] == 0
    assert receipt["production"] is False and receipt["source_stable"] is None
    assert receipt["tables"]["app_session_checkpoints"]["insert"] >= 1
    assert _stored(target, "app_session_checkpoints", checkpoint) == []
    assert source.main_bytes() == before
    if isinstance(target, RecordingDb):
        assert target.read_only
        assert not any(sql.startswith(("LOCK TABLE", "INSERT")) for sql in target.statements)


# --------------------------------------------------------------------------- #
# sessions scope: --apply is honoured
# --------------------------------------------------------------------------- #
class SessionsDb:
    """Records the transaction the sessions reconciler opens."""

    def __init__(self):
        self.transactions = []

    def assert_schema_current(self):
        return None

    @contextmanager
    def transaction(self, *, isolation, read_only):
        self.transactions.append((isolation, read_only))
        yield self

    def execute(self, sql, params=()):
        return _Result()


@pytest.fixture
def sessions_db(monkeypatch):
    database = SessionsDb()
    inserted = []
    monkeypatch.setattr(RECONCILE, "_platform_db", lambda: database)
    monkeypatch.setattr(RECONCILE, "_assert_target_columns", lambda connection: None)
    monkeypatch.setattr(RECONCILE, "_postgres_snapshot",
                        lambda connection: {table: [] for table in RECONCILE.TABLE_COLUMNS})
    monkeypatch.setattr(RECONCILE, "_insert_snapshot",
                        lambda connection, rows: inserted.append(rows) or
                        {table: 0 for table in RECONCILE.TABLE_COLUMNS})
    database.inserted = inserted
    return database


def test_sessions_backfill_without_apply_is_a_read_only_dry_run(source, sessions_db, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("a dry run bootstrapped the SQLite source")

    monkeypatch.setattr(RECONCILE, "_ensure_source_schema", forbidden)
    before = source.main_bytes()
    assert RECONCILE.main(["--mode", "backfill", "--scope", "sessions", "--sqlite", str(source.path)]) == 1
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["dry_run"] is True and receipt["inserted_total"] == 0
    assert receipt["tables"]["app_sessions"]["insertable_count"] == 1
    assert sessions_db.transactions == [("repeatable read", True)]
    assert sessions_db.inserted == []
    assert source.main_bytes() == before


def test_sessions_backfill_with_apply_inserts_without_touching_a_complete_source(
        source, sessions_db, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("a complete source was opened writable")

    monkeypatch.setattr(RECONCILE, "_ensure_source_schema", forbidden)
    before = source.main_bytes()
    RECONCILE.main(["--mode", "backfill", "--scope", "sessions", "--apply", "--sqlite", str(source.path)])
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["dry_run"] is False
    assert sessions_db.transactions == [("serializable", False)]
    assert len(sessions_db.inserted) == 1
    assert len(sessions_db.inserted[0]["app_sessions"]) == 1
    assert source.main_bytes() == before


def test_sessions_apply_bootstraps_only_a_missing_source(tmp_path, sessions_db, monkeypatch):
    calls = []
    monkeypatch.setattr(RECONCILE, "_ensure_source_schema", lambda path: calls.append(path))
    monkeypatch.setattr(RECONCILE, "_sqlite_snapshot",
                        lambda path: {table: [] for table in RECONCILE.TABLE_COLUMNS})
    missing = tmp_path / "missing.db"
    RECONCILE.reconcile(sqlite_path=missing, mode="backfill", apply=True)
    assert calls == [missing]


def test_sessions_parity_refuses_apply(source, sessions_db, capsys):
    assert RECONCILE.main(["--mode", "parity", "--scope", "sessions", "--apply",
                           "--sqlite", str(source.path)]) == 2
    assert "--apply is only valid with --mode backfill" in capsys.readouterr().err
    assert sessions_db.transactions == []


@requires_database
def test_sessions_dry_run_and_apply_against_postgres(source, capsys):
    database = RECONCILE._platform_db()
    database.assert_schema_current()
    argv = ["--mode", "backfill", "--scope", "sessions", "--sqlite", str(source.path)]
    RECONCILE.main(argv)
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
    with database.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM app_sessions WHERE session_id = %s", (source.session_id,))
        assert cur.fetchone()["n"] == 0
    RECONCILE.main(argv + ["--apply"])
    assert json.loads(capsys.readouterr().out)["dry_run"] is False
    with database.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM app_sessions WHERE session_id = %s", (source.session_id,))
        assert cur.fetchone()["n"] == 1


# --------------------------------------------------------------------------- #
# read-only source: the production rail mounts leaf-state readOnly
# --------------------------------------------------------------------------- #
@contextmanager
def _read_only_mount(source: Source):
    """The rail's view of production: leaf-state mounted readOnly while the live
    app holds the WAL database open read-write (so -wal and -shm exist)."""
    import stat

    live_app = sqlite3.connect(str(source.path))
    live_app.execute("SELECT count(*) FROM sessions").fetchone()
    directory = source.path.parent
    assert (directory / (source.path.name + "-shm")).exists()
    for path in directory.iterdir():
        path.chmod(stat.S_IREAD)
    directory.chmod(stat.S_IREAD | stat.S_IEXEC)
    try:
        yield directory
    finally:
        directory.chmod(stat.S_IRWXU)
        for path in directory.iterdir():
            path.chmod(stat.S_IREAD | stat.S_IWRITE)
        live_app.close()


@pytest.fixture
def read_only_source(source):
    with _read_only_mount(source):
        yield source


def _snapshot_dir(directory: Path) -> dict:
    return {path.name: path.read_bytes() for path in sorted(directory.iterdir())}


def test_sessions_apply_reads_a_read_only_source_and_writes_only_postgres(
        source, read_only_source, sessions_db, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("the backfill opened the SQLite source writable")

    monkeypatch.setattr(RECONCILE, "_ensure_source_schema", forbidden)
    monkeypatch.setattr(RECONCILE, "_legacy_connection", forbidden)
    before = _snapshot_dir(source.path.parent)
    RECONCILE.main(["--mode", "backfill", "--scope", "sessions", "--apply", "--sqlite", str(source.path)])
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["dry_run"] is False and receipt["source_stable"] is True
    assert len(sessions_db.inserted) == 1 and len(sessions_db.inserted[0]["app_sessions"]) == 1
    assert _snapshot_dir(source.path.parent) == before


def test_annex_production_apply_reads_a_read_only_source(source, target, production_env, monkeypatch, capsys):
    checkpoint = source.checkpoint()
    policy = source.policy()
    with _read_only_mount(source) as directory:
        before = _snapshot_dir(directory)
        argv = _GOOD + ["--apply", "--approval", "txn-annex-ro", "--receipt", "-"]
        assert RECONCILE.main(argv) == 0
        receipt = json.loads(capsys.readouterr().out)
        assert receipt["success"] and receipt["source_stable"] is True, receipt
        assert _snapshot_dir(directory) == before
    assert _stored(target, "app_session_checkpoints", checkpoint) == [checkpoint]
    assert _stored(target, "app_session_policies", policy) == [policy]


@requires_database
def test_sessions_apply_against_postgres_from_a_read_only_source(source, read_only_source, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("the backfill opened the SQLite source writable")

    monkeypatch.setattr(RECONCILE, "_ensure_source_schema", forbidden)
    database = RECONCILE._platform_db()
    database.assert_schema_current()
    before = _snapshot_dir(source.path.parent)
    assert RECONCILE.main(["--mode", "backfill", "--scope", "sessions", "--apply",
                           "--sqlite", str(source.path)]) in (0, 1)
    assert json.loads(capsys.readouterr().out)["inserted"]["app_sessions"] == 1
    with database.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM app_sessions WHERE session_id = %s", (source.session_id,))
        assert cur.fetchone()["n"] == 1
    assert _snapshot_dir(source.path.parent) == before


# --------------------------------------------------------------------------- #
# refresh: recovery when SQLite changed a row after an earlier backfill
# --------------------------------------------------------------------------- #
def test_refresh_replaces_drifted_and_stale_rows_from_the_source(source, target, production_env, capsys):
    policy = source.policy(policy="plan_first")
    kept = source.checkpoint()
    assert RECONCILE.reconcile_annex(sqlite_path=source.path, apply=True, production=True,
                                     approval="txn-annex-8")["success"]
    # The live app (annex still legacy) changes the policy in place in SQLite only,
    # and PostgreSQL holds a row the source no longer has.
    conn = sqlite3.connect(str(source.path))
    conn.execute("UPDATE session_policies SET policy = 'confirm_all' WHERE session_id = ?",
                 (policy["session_id"],))
    conn.commit()
    conn.close()
    stale = dict(kept, checkpoint_id=_unique("stale-target-only"))
    _seed(target, "app_session_checkpoints", stale)

    blocked = RECONCILE.reconcile_annex(sqlite_path=source.path, apply=True, production=True,
                                        approval="txn-annex-8")
    assert not blocked["success"] and blocked["tables"]["app_session_policies"]["conflict"] == 1

    before = source.main_bytes()
    argv = _GOOD + ["--apply", "--refresh", "--approval", "txn-annex-9", "--receipt", "-"]
    assert RECONCILE.main(argv) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["success"] and receipt["refresh"] is True and receipt["source_stable"] is True, receipt
    assert receipt["tables"]["app_session_checkpoints"]["deleted"] >= 2
    assert receipt["tables"]["app_session_policies"]["conflict"] == 0
    assert _stored(target, "app_session_policies", policy) == [dict(policy, policy="confirm_all")]
    assert _stored(target, "app_session_checkpoints", kept) == [kept]
    assert _stored(target, "app_session_checkpoints", stale) == []
    assert source.main_bytes() == before


def test_refresh_rolls_back_entirely_when_the_source_moves(source, target, production_env, monkeypatch):
    first = source.checkpoint(checkpoint_id=_unique("a-first"))
    assert RECONCILE.reconcile_annex(sqlite_path=source.path, apply=True, production=True,
                                     approval="txn-annex-10")["success"]
    late = {}
    real = RECONCILE._annex_target_batch

    def write_mid_run(connection, manifest, keys, deadline):
        if not late:
            late.update(source.checkpoint(checkpoint_id=_unique("b-late")))
        return real(connection, manifest, keys, deadline)

    monkeypatch.setattr(RECONCILE, "_annex_target_batch", write_mid_run)
    receipt = RECONCILE.reconcile_annex(sqlite_path=source.path, apply=True, production=True,
                                        approval="txn-annex-10", refresh=True)
    assert not receipt["success"] and receipt["source_stable"] is False
    assert all(entry["deleted"] == 0 for entry in receipt["tables"].values())
    assert _stored(target, "app_session_checkpoints", first) == [first]  # delete rolled back


@pytest.mark.parametrize("argv", [
    ["--mode", "backfill", "--scope", "annex", "--apply", "--refresh"],
    ["--mode", "parity", "--scope", "all", "--require-exact", "--production"],
    ["--mode", "baseline", "--production", "--cluster", "c", "--receipt", "r.json"],
    ["--mode", "parity", "--scope", "all", "--require-exact", "--approval", "txn-annex-1"],
])
def test_flags_outside_their_mode_refuse_before_any_store(monkeypatch, capsys, argv):
    _forbid_stores(monkeypatch)
    assert RECONCILE.main(argv) == 2
    assert capsys.readouterr().err


def test_refresh_api_requires_production(source, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("a refused refresh touched a store")

    monkeypatch.setattr(RECONCILE, "_platform_db", forbidden)
    monkeypatch.setattr(RECONCILE.sqlite3, "connect", forbidden)
    with pytest.raises(RECONCILE.AnnexError, match="requires --production"):
        RECONCILE.reconcile_annex(sqlite_path=source.path, apply=True, refresh=True)


# --------------------------------------------------------------------------- #
# a lazily created annex table that production never created
# --------------------------------------------------------------------------- #
def _drop(source: Source, table: str) -> None:
    conn = sqlite3.connect(str(source.path))
    try:
        conn.execute(f"DROP TABLE {table}")
        conn.commit()
    finally:
        conn.close()


def test_a_missing_checkpoints_table_is_zero_rows_in_a_dry_run(source, target, production_env, capsys):
    _drop(source, "session_checkpoints")
    source.policy()
    assert RECONCILE.main(["--mode", "backfill", "--scope", "annex", "--receipt", "-"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["success"], receipt
    assert receipt["schema_identities"]["sqlite"]["session_checkpoints"] is None
    checkpoints = receipt["tables"]["app_session_checkpoints"]
    assert checkpoints["scanned"] == checkpoints["insert"] == checkpoints["orphan"] == 0
    assert receipt["tables"]["app_session_policies"]["insert"] == 1


def test_production_apply_with_a_missing_table_and_no_rows_is_a_no_op(source, target, production_env, capsys):
    # Production's shape: no session_checkpoints table, an empty session_policies.
    _drop(source, "session_checkpoints")
    with _read_only_mount(source) as directory:
        before = _snapshot_dir(directory)
        argv = _GOOD + ["--apply", "--approval", "txn-annex-empty", "--receipt", "-"]
        assert RECONCILE.main(argv) == 0
        receipt = json.loads(capsys.readouterr().out)
        assert _snapshot_dir(directory) == before
    assert receipt["success"] and receipt["source_stable"] is True, receipt
    assert receipt["inserted_total"] == 0
    assert all(entry["scanned"] == 0 for entry in receipt["tables"].values())
    # Same answer on a re-run, and with --refresh.
    assert RECONCILE.reconcile_annex(sqlite_path=source.path, apply=True, production=True,
                                     approval="txn-annex-empty")["source_digest"] == receipt["source_digest"]


def test_a_table_created_mid_run_but_still_empty_is_not_a_moved_source(source, target, production_env,
                                                                      monkeypatch):
    _drop(source, "session_checkpoints")
    created = []
    real = RECONCILE._annex_target_batch

    def create_mid_run(connection, manifest, keys, deadline):
        if not created:
            conn = sqlite3.connect(str(source.path))
            conn.execute("CREATE TABLE session_checkpoints (checkpoint_id TEXT PRIMARY KEY,"
                         " session_id TEXT, tenant_id TEXT, drawing_id TEXT, drawing_version TEXT,"
                         " transcript_seq INTEGER, label TEXT, created_at REAL)")
            conn.commit()
            conn.close()
            created.append(True)
        return real(connection, manifest, keys, deadline)

    source.policy()
    monkeypatch.setattr(RECONCILE, "_annex_target_batch", create_mid_run)
    receipt = RECONCILE.reconcile_annex(sqlite_path=source.path, apply=True, production=True,
                                        approval="txn-annex-lazy")
    assert created and receipt["success"] and receipt["source_stable"] is True, receipt


@pytest.mark.parametrize("ddl,needle", [
    ("CREATE TABLE session_checkpoints (checkpoint_id TEXT PRIMARY KEY, session_id TEXT)",
     "annex: SQLite session_checkpoints missing manifest columns"),
    ("CREATE TABLE session_checkpoints (checkpoint_id TEXT PRIMARY KEY, session_id TEXT, tenant_id TEXT,"
     " drawing_id TEXT, drawing_version TEXT, transcript_seq TEXT, label TEXT, created_at REAL)",
     "annex: SQLite session_checkpoints column types differ"),
    ("CREATE TABLE Session_Checkpoints (checkpoint_id TEXT PRIMARY KEY, session_id TEXT)",
     "annex: SQLite session_checkpoints missing manifest columns"),
    ("CREATE VIEW session_checkpoints AS SELECT 'k' AS checkpoint_id, 's' AS session_id, 't' AS tenant_id,"
     " NULL AS drawing_id, NULL AS drawing_version, 0 AS transcript_seq, NULL AS label, 0.0 AS created_at",
     "annex: SQLite session_checkpoints"),
])
def test_an_existing_malformed_annex_table_still_refuses(source, target, production_env, ddl, needle):
    _drop(source, "session_checkpoints")
    conn = sqlite3.connect(str(source.path))
    conn.execute(ddl)
    conn.commit()
    conn.close()
    receipt = RECONCILE.reconcile_annex(sqlite_path=source.path, apply=True, production=True,
                                        approval="txn-annex-bad")
    assert not receipt["success"] and receipt["inserted_total"] == 0
    assert receipt["error"].startswith(needle), receipt["error"]


class _SchemaPool:
    """Pins every borrowed connection to a private schema, so exact parity
    sees only this test's tables (it rejects target-only rows by design)."""

    def __init__(self, database, schema):
        self.database, self.schema = database, schema

    def get_pool(self):
        return self

    @contextmanager
    def connection(self, *, timeout):
        with self.database.get_pool().connection(timeout=timeout) as conn:
            conn.autocommit = True
            conn.execute(f'SET search_path TO "{self.schema}"')
            conn.autocommit = False
            try:
                yield conn
            finally:
                conn.autocommit = True
                conn.execute("RESET search_path")
                conn.autocommit = False


@pytest.fixture(scope="module")
def _private_schema_module():
    """One private schema per module (CREATE SCHEMA is module-scoped by hygiene rule)."""
    if not os.environ.get("DATABASE_URL"):
        pytest.skip(DB_SKIP_REASON)
    database = RECONCILE._platform_db()
    database.assert_schema_current()
    schema = "annex_parity_" + uuid.uuid4().hex
    tables = tuple(RECONCILE._parity_tables())
    with database.transaction() as connection:
        parent = connection.execute("SELECT current_schema() AS schema").fetchone()["schema"]
        connection.execute(f'CREATE SCHEMA "{schema}"')
        for table in tables:
            connection.execute(f'CREATE TABLE "{schema}".{table} (LIKE "{parent}".{table} INCLUDING ALL)')
    try:
        yield database, schema, tables
    finally:
        with database.transaction() as connection:
            connection.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.fixture
def private_schema(monkeypatch, _private_schema_module):
    database, schema, tables = _private_schema_module
    with database.transaction() as connection:
        connection.execute("TRUNCATE TABLE " + ", ".join(f'"{schema}".{t}' for t in tables) + " CASCADE")
    monkeypatch.setattr(RECONCILE, "_platform_db", lambda: _SchemaPool(database, schema))
    return database, schema


@requires_database
def test_exact_parity_passes_with_a_missing_annex_table_against_an_empty_target(
        tmp_path, _template, private_schema, capsys):
    path = tmp_path / "state" / "sessions.db"
    path.parent.mkdir()
    shutil.copy2(_template, path)
    conn = sqlite3.connect(str(path))
    conn.execute("DROP TABLE session_checkpoints")
    conn.commit()
    conn.close()
    assert RECONCILE.main(["--mode", "parity", "--scope", "all", "--require-exact", "--sqlite", str(path),
                           "--receipt", str(tmp_path / "parity.json")]) == 0, capsys.readouterr()
    receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert receipt["success"] and receipt["completed"], receipt


@requires_database
def test_exact_parity_still_refuses_a_malformed_annex_table(tmp_path, _template, private_schema, capsys):
    path = tmp_path / "state" / "sessions.db"
    path.parent.mkdir()
    shutil.copy2(_template, path)
    conn = sqlite3.connect(str(path))
    conn.execute("DROP TABLE session_checkpoints")
    conn.execute("CREATE TABLE session_checkpoints (checkpoint_id TEXT PRIMARY KEY, session_id TEXT)")
    conn.commit()
    conn.close()
    assert RECONCILE.main(["--mode", "parity", "--scope", "all", "--require-exact", "--sqlite", str(path),
                           "--receipt", str(tmp_path / "parity.json")]) == 2
    receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert not receipt["success"] and not receipt["completed"]
    assert "SQLite session_checkpoints missing columns" in json.dumps(receipt), receipt


@requires_database
def test_exact_parity_sees_a_target_only_row_when_the_source_table_is_missing(
        tmp_path, _template, private_schema, capsys):
    database, schema = private_schema
    path = tmp_path / "state" / "sessions.db"
    path.parent.mkdir()
    shutil.copy2(_template, path)
    conn = sqlite3.connect(str(path))
    conn.execute("DROP TABLE session_checkpoints")
    conn.commit()
    conn.close()
    with database.transaction() as connection:
        connection.execute(f'INSERT INTO "{schema}".app_session_checkpoints'
                           " (checkpoint_id, session_id, tenant_id, transcript_seq, created_at)"
                           " VALUES (%s, %s, %s, 0, 1.5)", (_unique("checkpoint"), "s", "t"))
    assert RECONCILE.main(["--mode", "parity", "--scope", "all", "--require-exact", "--sqlite", str(path),
                           "--receipt", str(tmp_path / "parity.json")]) == 1
