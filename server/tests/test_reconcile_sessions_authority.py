"""Contract tests for scripts/reconcile_sessions_authority.py.

The seven schema traps between the legacy SQLite session store and the
PostgreSQL authority ARE the acceptance surface for this reconciler: an
implementation that ignores them produces a green parity run that is lying.
Every trap below has a test that fails when its guard is removed, so these are
mutation-proven rather than merely present.

The live tests require an explicit DATABASE_URL and skip cleanly otherwise. The
pure-logic tests always run.
"""
from __future__ import annotations

import errno
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import uuid
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[2]
RECONCILE_PATH = ROOT / "scripts" / "reconcile_sessions_authority.py"
SESSIONS_MIGRATION = (
    ROOT / "platform" / "migrations" / "0012_sessions.sql"
).read_text(encoding="utf-8")
SCOPE_MIGRATION_NAME = "0053_session_scope.sql"
SCOPE_MIGRATION = (
    ROOT / "platform" / "migrations" / SCOPE_MIGRATION_NAME
).read_text(encoding="utf-8")
INVENTORY = (ROOT / "platform" / "authority-inventory.json").read_text(encoding="utf-8")
APP_DOCKERFILE = ROOT / "deploy" / "Dockerfile.app"
MODEL_MIGRATION = "0019_sessions_model.sql"
SUBJECT_MIGRATION = "0022_sessions_active_turn_subject.sql"

_SPEC = importlib.util.spec_from_file_location(
    "reconcile_sessions_authority", RECONCILE_PATH
)
assert _SPEC and _SPEC.loader
RECONCILE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(RECONCILE)

requires_database = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="PostgreSQL integration test requires explicit DATABASE_URL",
)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4()}"


class Source:
    """A legacy SQLite session store built through the app's own bootstrap."""

    def __init__(self, path: Path, template: Path | None = None) -> None:
        self.path = path
        self._template = template
        self.tenant = _unique("tenant")

    def _ensure_ready(self) -> None:
        if self.path.exists():
            return
        if self._template is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self._template, self.path)
            return
        with RECONCILE._legacy_connection(self.path):
            pass

    @contextmanager
    def _fast_conn(self):
        self._ensure_ready()
        conn = sqlite3.connect(str(self.path))
        try:
            conn.execute("PRAGMA synchronous=OFF")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def session(self, **overrides):
        row = {
            "session_id": _unique("session"),
            "tenant_id": self.tenant,
            "drawing_id": _unique("drawing"),
            "status": "active",
            "created_at": 1754500000.5,
            "updated_at": 1754500001.5,
            "last_seq": 0,
            "active_turn_id": None,
            "turn_started_at": None,
            "active_turn_tier": None,
            "active_turn_subject": None,
            "model": None,
        }
        row.update(overrides)
        self._insert("sessions", row)
        return row

    def event(self, session_id: str, *, advance_last_seq: bool = True, **overrides):
        row = {
            "session_id": session_id,
            "seq": 1,
            "turn_id": _unique("turn"),
            "type": "message",
            "data_json": json.dumps({"z": 1, "a": {"nested": [1, 2]}}),
            "created_at": 1754500002.25,
        }
        row.update(overrides)
        columns = ",".join(row)
        marks = ",".join("?" for _ in row)
        with self._fast_conn() as conn:
            conn.execute(
                f"INSERT INTO session_events ({columns}) VALUES ({marks})",
                tuple(row.values()),
            )
            if advance_last_seq and row["seq"] is not None:
                # append_event allocates seq as last_seq+1 and writes both in one
                # transaction, so a faithful source never has an event outrunning
                # its session's last_seq. Tests that want that corruption pass
                # advance_last_seq=False.
                conn.execute(
                    "UPDATE sessions SET last_seq = MAX(last_seq, ?) WHERE session_id = ?",
                    (row["seq"], session_id),
                )
        return row

    def approval(self, session_id: str, **overrides):
        row = {
            "confirmation_id": _unique("confirmation"),
            "session_id": session_id,
            "tenant_id": self.tenant,
            "turn_id": _unique("turn"),
            "tool": "write_file",
            "params_json": json.dumps({"path": "a.dwg"}),
            "capability": "drawing.write",
            "rationale": "because",
            "kind": "tool",
            "payload_json": None,
            "decided": 1,
            "approved": 1,
            "decided_by": "auth0|alice",
            "created_at": 1754500003.125,
            "expires_at": 1754500903.125,
            "consumed": 1,
        }
        row.update(overrides)
        self._insert("approvals", row)
        return row

    def _insert(self, table: str, row: dict) -> None:
        columns = ",".join(row)
        marks = ",".join("?" for _ in row)
        with self._fast_conn() as conn:
            conn.execute(
                f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(row.values())
            )

    def raw(self, statement: str, args: tuple = ()) -> None:
        with self._fast_conn() as conn:
            conn.execute(statement, args)

    def drop_identity_index(self) -> None:
        """Rewrite `sessions` the way a database predating UNIQUE was written.

        SQLite refuses to DROP the auto-index backing a UNIQUE constraint, so
        the only faithful way to reproduce a legacy store that carries duplicate
        (tenant_id, drawing_id) pairs is to recreate the table without it.
        """
        with self._fast_conn() as conn:
            columns = ", ".join(
                f"{name} {kind}" for name, kind in (
                    ("session_id", "TEXT PRIMARY KEY"), ("tenant_id", "TEXT NOT NULL"),
                    ("drawing_id", "TEXT NOT NULL"), ("status", "TEXT NOT NULL"),
                    ("created_at", "REAL"), ("updated_at", "REAL"),
                    ("last_seq", "INTEGER DEFAULT 0"), ("active_turn_id", "TEXT"),
                    ("turn_started_at", "REAL"), ("active_turn_tier", "TEXT"),
                    ("active_turn_subject", "TEXT"), ("model", "TEXT"),
                    ("scope_kind", "TEXT"), ("scope_handle", "TEXT"),
                    ("title", "TEXT"),
                    ("turn_count", "INTEGER NOT NULL DEFAULT 0"),
                )
            )
            conn.execute("ALTER TABLE sessions RENAME TO sessions_indexed")
            conn.execute(f"CREATE TABLE sessions ({columns})")
            conn.execute("INSERT INTO sessions SELECT * FROM sessions_indexed")
            conn.execute("DROP TABLE sessions_indexed")


@pytest.fixture(scope="module")
def _source_template(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("source-template") / "sessions.db"
    with RECONCILE._legacy_connection(path) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return path


@pytest.fixture(scope="module")
def _annex_source_template(tmp_path_factory, _source_template) -> Path:
    path = tmp_path_factory.mktemp("annex-template") / "sessions.db"
    shutil.copy2(_source_template, path)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute(
            "CREATE TABLE session_checkpoints (checkpoint_id TEXT PRIMARY KEY,"
            " session_id TEXT, tenant_id TEXT, drawing_id TEXT, drawing_version TEXT,"
            " transcript_seq INTEGER, label TEXT, created_at REAL)"
        )
        conn.execute(
            "CREATE TABLE session_policies (session_id TEXT PRIMARY KEY,"
            " tenant_id TEXT NOT NULL, policy TEXT NOT NULL, updated_at REAL)"
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return path


@pytest.fixture
def source(tmp_path, _source_template) -> Source:
    return Source(tmp_path / "sessions.db", template=_source_template)


@pytest.fixture(scope="module")
def target_ready():
    """(database identity, effective DSN) pairs whose readiness preflight passed."""
    return set()


@pytest.fixture
def target(target_ready):
    database = RECONCILE._platform_db()
    key = (id(database), os.environ.get("DATABASE_URL"))
    if key not in target_ready:
        # Base readiness once per module and DSN; cached only after it passes.
        # Schema-drift cases still run a fresh preflight themselves.
        database.assert_schema_current()
        target_ready.add(key)
    return database


def _rows(database, table: str, **where) -> list[dict]:
    clause = " AND ".join(f"{column} = %s" for column in where)
    with database.cursor() as cur:
        cur.execute(f"SELECT * FROM {table} WHERE {clause}", tuple(where.values()))
        return [dict(row) for row in cur.fetchall()]


def test_drop_identity_index_preserves_the_current_legacy_session_shape(source):
    """The duplicate-identity fixture must not lag the live SQLite schema."""
    first = source.session(
        scope_kind="drawing",
        scope_handle="drawing-scope",
        title="Scoped conversation",
        turn_count=1,
    )
    with RECONCILE._legacy_connection(source.path) as conn:
        before = [tuple(row) for row in conn.execute("PRAGMA table_info(sessions)")]

    source.drop_identity_index()

    with RECONCILE._legacy_connection(source.path) as conn:
        after = [tuple(row) for row in conn.execute("PRAGMA table_info(sessions)")]
    assert after == before
    # The one intended delta is that a second row can now use the same legacy
    # tenant-and-drawing identity, which lets the trap-6 test reach the gate.
    source.session(drawing_id=first["drawing_id"])


# --------------------------------------------------------------------------- #
# pure logic: interface, ordering, and normalization
# --------------------------------------------------------------------------- #
def test_interface_mirrors_the_customization_reconciler():
    """The inventory records this exact command shape, so pin it."""
    for name in (
        "_platform_db", "authority_digest", "authority_counts", "_is_locked_error",
        "_ensure_source_schema", "_sqlite_snapshot", "_postgres_snapshot",
        "_insert_snapshot", "_indexed_snapshot", "_missing_source_rows",
        "_target_only_counts", "reconcile", "main",
    ):
        assert hasattr(RECONCILE, name), f"missing {name}"
    parser_error = subprocess.run(
        [sys.executable, str(RECONCILE_PATH), "--mode", "sideways", "--sqlite", "x"],
        capture_output=True, text=True,
    )
    assert parser_error.returncode != 0
    assert "backfill" in parser_error.stderr and "parity" in parser_error.stderr


def test_inventory_declares_both_commands_for_the_sessions_authority():
    inventory = json.loads(INVENTORY)
    entry = next(
        item for item in inventory["authorities"]
        if item["id"] == "app_sessions_and_approvals"
    )
    assert entry["backfill"]["command"] == (
        "python /app/scripts/reconcile_sessions_authority.py --mode backfill"
    )
    assert entry["parity"]["command"] == (
        "python /app/scripts/reconcile_sessions_authority.py --mode parity"
    )
    assert entry["backfill"]["status"] != "new_writes_only"
    assert entry["parity"]["status"] != "runtime_shadow_available"


def test_inventory_records_the_measured_staging_selection():
    """The field this lane closed. It read 'is not recorded' before.

    WHAT CHANGED HERE, and why it is not a loosened gate. This test used to
    assert the literal value ``dual_write_shadow`` and the literal revision
    ``leaf-platform-app-alt:27``. Both were true when written and both are now
    false: the P4A typed cutover moved the selector to ``postgres`` AND moved
    the serving color, so a snapshot pin failed twice over. Worse, it made the
    stale record load-bearing, so the next person to correct the inventory reded
    a test for doing the right thing, which is how a false record survives.

    So the snapshot is gone and the PROPERTY it existed to protect stays: the
    staging selection is a real measurement, its value is one this authority's
    own selector declares, and its evidence cites BOTH layers -- a task
    definition revision and an image digest -- because a task definition alone
    cannot establish a selection when an image ENV survives an absent override.
    That last half is a strengthening: the old record cited only a revision, so
    a revert to the pre-branch evidence now reds where it used to pass.

    None of it decays on remeasurement. The status assertion admits ``verified``
    as well, because the vocabulary defines that as "measured AND reconciled",
    so pinning ``measured`` alone would red the one upgrade this record can
    legitimately receive -- which is the same snapshot trap, one field over.
    Blanking the evidence, dropping either layer's citation, downgrading the
    status, or recording a mode the selector does not allow all still red.
    """
    inventory = json.loads(INVENTORY)
    entry = next(
        item for item in inventory["authorities"]
        if item["id"] == "app_sessions_and_approvals"
    )
    staging = entry["current_selection"]["staging"]
    assert staging["status"] in {"measured", "verified"}
    if staging["status"] == "verified":
        # Admitting the upgrade is not the same as admitting the CLAIM. The
        # vocabulary defines verified as "measured AND reconciled", and this
        # authority's reconciliation is the backfill and parity commands, so a
        # record may only call itself verified once both report complete. Without
        # this, widening the status set would have quietly retired a guard the
        # old literal `== "measured"` gave for free.
        assert entry["backfill"]["status"] == "complete"
        assert entry["parity"]["status"] == "complete"
    selector = next(
        item for item in entry["selectors"]
        if item["name"] == "LEAF_SESSIONS_STORE"
    )
    assert staging["value"] in selector["allowed_modes"]
    # Both layers, or the record does not support its own status.
    assert re.search(r"leaf-platform-app(-alt)?:\d+", staging["evidence"])
    assert "@sha256:" in staging["evidence"]


def test_app_image_contains_the_reconciliation_command():
    dockerfile = APP_DOCKERFILE.read_text(encoding="utf-8")
    assert (
        "COPY scripts/reconcile_sessions_authority.py "
        "/app/scripts/reconcile_sessions_authority.py"
    ) in dockerfile


# The WORKDIR-vs-COPY guard that used to live here now covers EVERY authority
# rather than just this one, so it sits with the other image-wiring contracts:
# see test_documented_authority_commands_resolve_in_the_image in
# server/tests/test_postgres_container_wiring.py.


def test_default_sqlite_path_tracks_the_app_resolution(monkeypatch, tmp_path):
    """A hardcoded path would reconcile a database nothing writes.

    Staging leaves SESSIONS_DB unset while deploy/README.md documents
    /data/state/sessions.db, so the only always-correct source is whatever
    session_store itself resolved.
    """
    store = RECONCILE._session_store()
    redirected = tmp_path / "redirected.db"
    monkeypatch.setattr(store, "DB_PATH", redirected)
    assert RECONCILE.default_sqlite_path() == redirected


def test_backfill_inserts_sessions_before_events():
    """TRAP 3: app_session_events.session_id REFERENCES app_sessions.

    _insert_snapshot iterates TABLE_COLUMNS directly, so the declaration order
    IS the insert order and reordering it would make every event insert fail.
    """
    assert list(RECONCILE.TABLE_COLUMNS) == [
        "app_sessions", "app_session_events", "app_approvals",
    ]
    assert "REFERENCES app_sessions(session_id) ON DELETE CASCADE" in SESSIONS_MIGRATION


def test_every_reconciled_table_is_owned_by_the_sessions_migration():
    for table in RECONCILE.TABLE_COLUMNS:
        assert f"CREATE TABLE IF NOT EXISTS {table}" in SESSIONS_MIGRATION
    assert set(RECONCILE.LEGACY_TABLES.values()) == {
        "sessions", "session_events", "approvals",
    }


def test_json_columns_are_compared_parsed_not_as_text():
    """TRAP 1: data_json is TEXT in SQLite and JSONB in PostgreSQL.

    JSONB does not preserve key order, so the two stores hand the same value
    back as differently ordered text. The COMPARISON must parse; _normalize
    deliberately keeps the raw text, because the insert path writes it through
    verbatim rather than re-serializing it.
    """
    def compare(text):
        return RECONCILE._comparable_row("app_session_events", {
            "session_id": "s", "seq": 1, "turn_id": None, "type": "message",
            "data_json": text, "created_at": 1.0,
        })

    assert compare('{"b": 1, "a": 2}') == compare('{"a": 2, "b": 1}')
    assert compare('{"b": 1, "a": 2}') != compare('{"b": 1, "a": 3}')
    assert RECONCILE._normalize(RECONCILE.JSON, '{"b": 1, "a": 2}') == '{"b": 1, "a": 2}'


def test_float_columns_are_compared_exactly_with_no_tolerance():
    """TRAP 4: REAL vs DOUBLE PRECISION.

    _shadow_equal compares whole dicts with a bare !=, so a tolerance here would
    certify a pair that a live shadow read then rejects.
    """
    value = 1754500000.123456
    assert RECONCILE._normalize(RECONCILE.FLOAT, value) == value
    one_ulp = value + 2.4e-7
    assert RECONCILE._normalize(RECONCILE.FLOAT, one_ulp) != value


def test_integer_flags_normalize_to_booleans_preserving_null():
    """TRAP 5: approvals.decided/approved/consumed are INTEGER 0/1 in SQLite."""
    assert RECONCILE._normalize(RECONCILE.BOOL, 1) is True
    assert RECONCILE._normalize(RECONCILE.BOOL, 0) is False
    assert RECONCILE._normalize(RECONCILE.BOOL, None) is None


def test_migration_gated_columns_name_their_migration():
    """TRAP 7: model arrives at 0019, active_turn_subject at 0022, the
    conversation scope envelope/title/turn_count at 0053."""
    assert RECONCILE._MIGRATION_COLUMNS[("app_sessions", "model")] == MODEL_MIGRATION
    assert (
        RECONCILE._MIGRATION_COLUMNS[("app_sessions", "active_turn_subject")]
        == SUBJECT_MIGRATION
    )
    for column in ("scope_kind", "scope_handle", "title", "turn_count"):
        assert (
            RECONCILE._MIGRATION_COLUMNS[("app_sessions", column)]
            == SCOPE_MIGRATION_NAME
        )


def test_every_0053_column_is_registered_for_reconciliation():
    """Review finding 8 regression guard, pure-logic (no DATABASE_URL needed).

    scope_kind/scope_handle/title landed in 0053 with no TABLE_COLUMNS entry:
    backfill silently wrote rows without them (and, since the title write is
    `title IS NULL` guarded, a backfilled session would re-title itself from
    a later prompt) and parity mode could not see them diverge. This reads
    the columns the migration ACTUALLY adds straight from its SQL, so a
    future column added to 0053 and forgotten here fails this test instead
    of silently skipping reconciliation, closing the gap the old
    order-only assertion (test_backfill_inserts_sessions_before_events)
    could not catch.
    """
    added = set(re.findall(r"ADD COLUMN IF NOT EXISTS (\w+)", SCOPE_MIGRATION))
    assert added == {"scope_kind", "scope_handle", "title", "turn_count"}
    assert added <= set(RECONCILE.TABLE_COLUMNS["app_sessions"])
    for column in added:
        assert ("app_sessions", column) in RECONCILE._MIGRATION_COLUMNS


def test_key_sample_is_bounded_and_hashed_never_raw():
    """confirmation_id is caller-supplied and can carry identifying text."""
    keys = [(f"session-{index}", index) for index in range(100)]
    sample = RECONCILE._key_sample(keys)
    assert len(sample) == RECONCILE._KEY_SAMPLE_LIMIT
    assert "session-0" not in " ".join(sample)
    expected = hashlib.sha256(b"session-0:0").hexdigest()[:16]
    assert sample[0] == expected


def test_locked_error_detection_covers_both_sqlite_phrasings():
    assert RECONCILE._is_locked_error(sqlite3.OperationalError("database is locked"))
    assert RECONCILE._is_locked_error(sqlite3.OperationalError("database is busy"))
    assert not RECONCILE._is_locked_error(sqlite3.OperationalError("no such table"))


def test_ensure_source_schema_retries_only_lock_errors_then_gives_up(monkeypatch):
    attempts = {"count": 0}

    def always_locked(_path):
        attempts["count"] += 1
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(RECONCILE, "_legacy_connection", always_locked)
    with pytest.raises(RuntimeError, match="stayed locked"):
        RECONCILE._ensure_source_schema(
            Path("unused"), attempts=3, backoff_seconds=0, sleep=lambda _s: None
        )
    assert attempts["count"] == 3

    def other_error(_path):
        raise sqlite3.OperationalError("no such table: sessions")

    monkeypatch.setattr(RECONCILE, "_legacy_connection", other_error)
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        RECONCILE._ensure_source_schema(
            Path("unused"), attempts=3, backoff_seconds=0, sleep=lambda _s: None
        )


# --------------------------------------------------------------------------- #
# live: core semantics
# --------------------------------------------------------------------------- #
@requires_database
def test_empty_source_reconciles_and_inserts_nothing(source):
    RECONCILE._ensure_source_schema(source.path)
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert receipt["reconciled"] is True
    assert receipt["inserted_total"] == 0
    assert receipt["source_counts"] == {
        "app_sessions": 0, "app_session_events": 0, "app_approvals": 0,
    }
    parity = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
    assert parity["reconciled"] is True


@requires_database
def test_parity_refuses_a_source_that_was_never_bootstrapped(source, tmp_path):
    empty = tmp_path / "never-touched.db"
    sqlite3.connect(str(empty)).close()
    with pytest.raises(RuntimeError, match="SQLite sessions source is incomplete"):
        RECONCILE.reconcile(sqlite_path=empty, mode="parity")


@requires_database
def test_backfill_then_parity_passes_and_carries_every_column(source, target):
    session = source.session(
        last_seq=1, active_turn_id="turn-live", turn_started_at=1754500004.75,
        active_turn_tier="hosted_pro", active_turn_subject="auth0|alice",
        model="claude-sonnet-5",
    )
    source.event(session["session_id"])
    approval = source.approval(session["session_id"])

    before = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
    assert before["reconciled"] is False
    assert before["tables"]["app_sessions"]["source_only_count"] == 1

    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert receipt["inserted"] == {
        "app_sessions": 1, "app_session_events": 1, "app_approvals": 1,
    }
    assert receipt["reconciled"] is True

    stored = _rows(target, "app_sessions", session_id=session["session_id"])[0]
    assert stored["active_turn_subject"] == "auth0|alice"
    assert stored["model"] == "claude-sonnet-5"
    assert stored["turn_started_at"] == 1754500004.75

    kept = _rows(target, "app_approvals", confirmation_id=approval["confirmation_id"])[0]
    # TRAP 5: SQLite INTEGER 1 must land as PostgreSQL BOOLEAN true.
    assert kept["decided"] is True and kept["approved"] is True
    assert kept["consumed"] is True
    assert kept["params_json"] == {"path": "a.dwg"}
    assert kept["payload_json"] is None

    after = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
    assert after["reconciled"] is True


@requires_database
def test_target_only_rows_are_expected_and_never_a_failure(source, target):
    """A DUAL-WRITING source leads to target-only rows, so they are not a failure.

    Named by the condition rather than by the environment, deliberately. This
    said "Staging dual-writes while this runs", which was true when written and
    stopped being true when staging's LEAF_SESSIONS_STORE went to `postgres`:
    only `dual_write` and `dual_write_shadow` are in
    `session_store._DUAL_WRITE_MODES`. The tolerance under test is a property of
    the MODE, and reading it as a property of staging is what makes a frozen
    source against a growing target look like a clean parity run.
    """
    session = source.session()
    RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    with target.transaction() as conn:
        conn.execute(
            "INSERT INTO app_sessions (session_id, tenant_id, drawing_id, status,"
            " created_at, updated_at, last_seq) VALUES (%s,%s,%s,'active',%s,%s,0)",
            (_unique("pg-only"), source.tenant, _unique("drawing"), 1.0, 1.0),
        )
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
    assert receipt["reconciled"] is True
    assert receipt["tables"]["app_sessions"]["target_only_count"] >= 1
    assert receipt["tables"]["app_sessions"]["source_only_count"] == 0
    assert session["session_id"]


@requires_database
def test_backfill_is_idempotent(source):
    session = source.session()
    source.event(session["session_id"])
    first = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert first["inserted_total"] == 2
    second = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert second["inserted_total"] == 0
    assert second["target_digest"] == first["target_digest"]


@requires_database
def test_backfill_never_overwrites_a_disagreeing_target_row(source, target):
    """PostgreSQL may hold the newer value, so a conflict is reported, not fixed."""
    session = source.session(status="active")
    RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    with target.transaction() as conn:
        conn.execute(
            "UPDATE app_sessions SET status = 'closed', updated_at = 9999.0"
            " WHERE session_id = %s",
            (session["session_id"],),
        )
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert receipt["reconciled"] is False
    assert receipt["tables"]["app_sessions"]["conflicting_count"] == 1
    assert receipt["inserted"]["app_sessions"] == 0
    survived = _rows(target, "app_sessions", session_id=session["session_id"])[0]
    assert survived["status"] == "closed"
    assert survived["updated_at"] == 9999.0

    parity = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
    assert parity["reconciled"] is False
    assert parity["tables"]["app_sessions"]["conflicting_count"] == 1


# --------------------------------------------------------------------------- #
# live: read-only proof
# --------------------------------------------------------------------------- #
@requires_database
def test_parity_is_read_only_on_both_stores(source, target):
    session = source.session()
    source.event(session["session_id"])
    RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    with RECONCILE._legacy_connection(source.path) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def digests():
        return {
            suffix or ".db": hashlib.sha256(
                Path(str(source.path) + suffix).read_bytes()
            ).hexdigest()
            for suffix in ("", "-wal", "-shm")
            if Path(str(source.path) + suffix).exists()
        }

    before_files = digests()
    before_logical = RECONCILE.authority_digest(RECONCILE._sqlite_snapshot(source.path))
    before_target = RECONCILE.reconcile(
        sqlite_path=source.path, mode="parity"
    )["target_digest"]

    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")

    # The WAL sidecars are transient shared-memory machinery that a READER
    # legitimately creates; the durable database file must not move.
    assert digests()[".db"] == before_files[".db"]
    assert RECONCILE.authority_digest(
        RECONCILE._sqlite_snapshot(source.path)
    ) == before_logical
    assert receipt["target_digest"] == before_target


@requires_database
def test_parity_read_only_is_enforced_not_merely_intended(source, target):
    """SQLite mode=ro and the PostgreSQL READ ONLY transaction both refuse writes."""
    source.session()
    resolved = source.path.resolve()
    connection = sqlite3.connect(f"file:{resolved.as_posix()}?mode=ro", uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly database"):
            connection.execute("DELETE FROM sessions")
    finally:
        connection.close()

    with pytest.raises(Exception) as excinfo:
        with target.transaction(isolation="repeatable read", read_only=True) as conn:
            conn.execute(
                "INSERT INTO app_sessions (session_id, tenant_id, drawing_id,"
                " status, created_at, updated_at, last_seq)"
                " VALUES (%s,%s,%s,'active',1.0,1.0,0)",
                (_unique("blocked"), source.tenant, _unique("drawing")),
            )
    assert "read-only" in str(excinfo.value).lower()


# --------------------------------------------------------------------------- #
# live: the seven traps
# --------------------------------------------------------------------------- #
@requires_database
def test_trap1_reordered_json_text_still_reconciles(source, target):
    """TRAP 1: JSONB does not preserve key order, so compare parsed values."""
    session = source.session()
    payload = {"zebra": 1, "alpha": {"inner": [3, 2, 1]}, "middle": "x"}
    source.event(session["session_id"], data_json=json.dumps(payload))
    RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    stored = _rows(target, "app_session_events", session_id=session["session_id"])[0]
    assert stored["data_json"] == payload
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
    assert receipt["reconciled"] is True
    assert receipt["tables"]["app_session_events"]["conflicting_count"] == 0


@requires_database
def test_trap2_non_positive_seq_is_reported_never_inserted(source, target):
    """TRAP 2: app_session_events carries CHECK (seq > 0); SQLite does not."""
    session = source.session()
    source.event(session["session_id"], seq=0)
    source.event(session["session_id"], seq=1)
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    events = receipt["tables"]["app_session_events"]
    assert events["blocked_reasons"] == {"non_positive_seq": 1}
    assert receipt["inserted"]["app_session_events"] == 1
    assert receipt["reconciled"] is False
    stored = _rows(target, "app_session_events", session_id=session["session_id"])
    assert [row["seq"] for row in stored] == [1]
    assert "CHECK (seq > 0)" in SESSIONS_MIGRATION


@requires_database
def test_trap3_orphan_event_is_reported_not_dropped_or_forced(source, target):
    """TRAP 3: the foreign key is mandatory, so a parentless event cannot insert."""
    session = source.session()
    source.event(session["session_id"])
    source.raw(
        "INSERT INTO session_events (session_id,seq,turn_id,type,data_json,created_at)"
        " VALUES (?,?,?,?,?,?)",
        ("no-such-session", 1, "turn-orphan", "message", json.dumps({}), 1.0),
    )
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    events = receipt["tables"]["app_session_events"]
    assert events["blocked_reasons"] == {"orphan_event": 1}
    assert events["blocked_count"] == 1
    assert receipt["inserted"]["app_session_events"] == 1
    assert receipt["reconciled"] is False
    assert _rows(target, "app_session_events", session_id="no-such-session") == []


@requires_database
def test_trap4_a_float_difference_is_a_conflict_not_a_rounding_allowance(
    source, target
):
    """TRAP 4: REAL vs DOUBLE PRECISION must not become a tolerance."""
    session = source.session(created_at=1754500000.123456)
    RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    stored = _rows(target, "app_sessions", session_id=session["session_id"])[0]
    assert stored["created_at"] == 1754500000.123456

    with target.transaction() as conn:
        conn.execute(
            "UPDATE app_sessions SET created_at = %s WHERE session_id = %s",
            (1754500000.1234562, session["session_id"]),
        )
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
    assert receipt["tables"]["app_sessions"]["conflicting_count"] == 1
    assert receipt["reconciled"] is False


@requires_database
def test_trap5_integer_flags_insert_into_boolean_columns(source, target):
    """TRAP 5: an uncoerced INTEGER cannot be inserted into a BOOLEAN column."""
    session = source.session()
    undecided = source.approval(
        session["session_id"], decided=0, approved=None, consumed=0,
    )
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert receipt["inserted"]["app_approvals"] == 1
    stored = _rows(
        target, "app_approvals", confirmation_id=undecided["confirmation_id"]
    )[0]
    assert stored["decided"] is False
    assert stored["approved"] is None
    assert stored["consumed"] is False
    assert RECONCILE.reconcile(
        sqlite_path=source.path, mode="parity"
    )["reconciled"] is True


@requires_database
def test_trap6_duplicate_identity_is_reported_never_forced(source, target):
    """TRAP 6: UNIQUE (tenant_id, drawing_id) on both sides."""
    drawing = _unique("shared-drawing")
    source.session(drawing_id=drawing)
    source.drop_identity_index()
    source.raw(
        "INSERT INTO sessions (session_id,tenant_id,drawing_id,status,created_at,"
        "updated_at,last_seq) VALUES (?,?,?,?,?,?,?)",
        (_unique("session"), source.tenant, drawing, "active", 1.0, 1.0, 0),
    )
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    sessions = receipt["tables"]["app_sessions"]
    assert sessions["blocked_reasons"] == {"duplicate_identity": 2}
    assert receipt["inserted"]["app_sessions"] == 0
    assert receipt["reconciled"] is False
    assert _rows(target, "app_sessions", tenant_id=source.tenant, drawing_id=drawing) == []
    assert "UNIQUE (tenant_id, drawing_id)" in SESSIONS_MIGRATION


@requires_database
def test_trap6_identity_already_held_by_another_session_is_reported(source, target):
    """TRAP 6: the collision can also be against a row PostgreSQL already holds."""
    drawing = _unique("contested-drawing")
    with target.transaction() as conn:
        conn.execute(
            "INSERT INTO app_sessions (session_id, tenant_id, drawing_id, status,"
            " created_at, updated_at, last_seq) VALUES (%s,%s,%s,'active',1.0,1.0,0)",
            (_unique("incumbent"), source.tenant, drawing),
        )
    source.session(drawing_id=drawing)
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    sessions = receipt["tables"]["app_sessions"]
    assert sessions["blocked_reasons"] == {"identity_conflict": 1}
    assert receipt["inserted"]["app_sessions"] == 0
    assert receipt["reconciled"] is False


@requires_database
@pytest.mark.parametrize(
    "column,migration",
    [
        ("model", MODEL_MIGRATION),
        ("active_turn_subject", SUBJECT_MIGRATION),
        ("scope_kind", SCOPE_MIGRATION_NAME),
        ("scope_handle", SCOPE_MIGRATION_NAME),
        ("title", SCOPE_MIGRATION_NAME),
        ("turn_count", SCOPE_MIGRATION_NAME),
    ],
)
def test_trap7_a_target_behind_its_migration_names_the_migration(
    source, target, column, migration
):
    """TRAP 7: fail with the migration to apply, not a driver error."""
    # Fresh preflight per drift case: proves the prior case's restore left the
    # target current before this one drops a column.
    target.assert_schema_current()
    source.session()
    scope_column = migration == SCOPE_MIGRATION_NAME
    with target.transaction() as conn:
        # 0053 puts CHECK constraints on its columns. CASCADE removes only
        # those dependent constraints so this test can reproduce a database
        # behind the migration instead of failing in its own setup.
        suffix = " CASCADE" if scope_column else ""
        conn.execute(f"ALTER TABLE app_sessions DROP COLUMN {column}{suffix}")
    try:
        with pytest.raises(RuntimeError) as excinfo:
            RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
        assert migration in str(excinfo.value)
        assert column in str(excinfo.value)
    finally:
        with target.transaction() as conn:
            if scope_column:
                # Restore the exact shipped type, default, and every CHECK the
                # dropped column owned. Re-adding all of 0053 is intentional:
                # it is idempotent and exercises the same recovery the error
                # tells an operator to use.
                for statement in target._split_sql_statements(SCOPE_MIGRATION):
                    conn.execute(statement)
            else:
                conn.execute(f"ALTER TABLE app_sessions ADD COLUMN {column} TEXT")
    # The restore must leave the reconciler working again, which proves the
    # failure came from the missing column rather than a poisoned connection.
    assert RECONCILE.reconcile(sqlite_path=source.path, mode="parity")["tables"]


# --------------------------------------------------------------------------- #
# live: findings from the sol-critic review of PR #488
# --------------------------------------------------------------------------- #
@requires_database
def test_events_under_a_conflicting_session_are_never_inserted(source, target):
    """A disputed parent must not receive children.

    If the source session row and the target row sharing its session_id
    disagree about tenant_id, inserting the source's events would file one
    tenant's events under another tenant's session.
    """
    session = source.session()
    RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    other_tenant = _unique("other-tenant")
    with target.transaction() as conn:
        conn.execute(
            "UPDATE app_sessions SET tenant_id = %s, drawing_id = %s"
            " WHERE session_id = %s",
            (other_tenant, _unique("other-drawing"), session["session_id"]),
        )
    source.event(session["session_id"], seq=1)

    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    events = receipt["tables"]["app_session_events"]
    assert "conflicting_parent_session" in events["blocked_reasons"]
    assert receipt["inserted"]["app_session_events"] == 0
    assert receipt["reconciled"] is False
    assert _rows(target, "app_session_events", session_id=session["session_id"]) == []
    # The disputed session itself is still only reported, never rewritten.
    survived = _rows(target, "app_sessions", session_id=session["session_id"])[0]
    assert survived["tenant_id"] == other_tenant


@requires_database
def test_last_seq_out_of_step_with_its_event_stream_is_reported(source, target):
    """The eighth invariant: seq is allocated as last_seq+1, so last_seq must
    dominate the stream. Backfilling a stale last_seq makes both stores agree
    on a broken state that collides on the first turn after the flip."""
    session = source.session(last_seq=0)
    source.event(session["session_id"], seq=1, advance_last_seq=False)
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    sessions = receipt["tables"]["app_sessions"]
    assert sessions["blocked_reasons"] == {"last_seq_mismatch": 1}
    assert receipt["inserted"]["app_sessions"] == 0
    assert receipt["reconciled"] is False
    assert _rows(target, "app_sessions", session_id=session["session_id"]) == []


@requires_database
def test_json_integer_is_not_certified_equal_to_json_true(source, target):
    """Python says 1 == True, so plain equality over parsed JSON would certify
    two distinguishable JSONB states as equal and exit 0."""
    session = source.session()
    source.event(session["session_id"], seq=1, data_json=json.dumps({"flag": 1}))
    RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert RECONCILE.reconcile(
        sqlite_path=source.path, mode="parity"
    )["reconciled"] is True

    with target.transaction() as conn:
        conn.execute(
            "UPDATE app_session_events SET data_json = %s::jsonb"
            " WHERE session_id = %s",
            (json.dumps({"flag": True}), session["session_id"]),
        )
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
    assert receipt["tables"]["app_session_events"]["conflicting_count"] == 1
    assert receipt["reconciled"] is False


def _encode_json(text):
    return json.dumps(
        RECONCILE._comparable_value(RECONCILE.JSON, text), sort_keys=True
    )


@pytest.mark.parametrize(
    "document,marker",
    [
        ("1", '["num","1E0"]'),
        ("0", '["num","0"]'),
        ('"x"', '["str","x"]'),
        ("true", '["bool",true]'),
        ("null", '["null"]'),
        ('{"a":1}', '["obj",[["a",["num","1E0"]]]]'),
        ('[1]', '["arr",[["num","1E0"]]]'),
        ('{"a":1}', '{"a":["num","1E0"]}'),
    ],
)
def test_a_document_cannot_impersonate_the_type_tags(document, marker):
    """The canonical form's own markers are ordinary JSON.

    Tagging only numbers meant a document literally containing the array
    ["num","1E0"] encoded identically to the number 1. Every JSON type is
    tagged recursively so no payload can forge a tag.
    """
    assert _encode_json(document) != _encode_json(marker)


@pytest.mark.parametrize(
    "left,right",
    [
        ("0.10", "0.1"), ("1e2", "100"), ("100.0", "100"), ("1E+2", "100"),
        ("-0", "0"), ("-0.0", "0"), ("0.0", "0"), ("1.000", "1"),
        ('{"a":1e2}', '{"a":100}'),
        # Equivalence must still hold BEYOND the context precision, where the
        # canonical form is built by hand rather than by normalize().
        ("1.00000000000000000000000000001000",
         "1.00000000000000000000000000001"),
        ("0.00000000000000000000000000000000000000", "0"),
    ],
)
def test_equivalent_json_numbers_never_read_as_a_conflict(left, right):
    """A gate that cries wolf gets overridden.

    parse_float alone leaves JSON integers as Python int, so 100 and 1e2 -- the
    SAME jsonb number written two ways -- would encode differently and report a
    conflict that does not exist. Every number goes through Decimal and one
    canonical form; -0 is folded to 0 because normalize() keeps the sign.
    """
    assert _encode_json(left) == _encode_json(right)


@pytest.mark.parametrize(
    "left,right",
    [
        ("0.1", "0.10000000000000001"),
        ("1", "1.0000000000000000000000001"),
        ("100", "1000"),
        # More than 28 significant digits: Decimal.normalize() rounds to the
        # active context precision before stripping zeros, so both of these
        # come back as "1" and would certify equal.
        ("1.00000000000000000000000000001", "1.00000000000000000000000000002"),
        ('{"n":1.00000000000000000000000000001}',
         '{"n":1.00000000000000000000000000002}'),
        ("-1.00000000000000000000000000001", "1.00000000000000000000000000001"),
        ('{"a":0.1}', '{"a":0.10000000000000001}'),
        ("1", '"1"'),
        ("true", '"true"'),
        ("null", '"null"'),
    ],
)
def test_different_json_values_never_certify_equal(left, right):
    assert _encode_json(left) != _encode_json(right)


def test_nan_and_infinity_are_refused_as_invalid_json():
    """jsonb rejects them; Python's json.loads accepts them by default."""
    for text in ("NaN", "Infinity", "-Infinity", '{"a": NaN}'):
        with pytest.raises(ValueError):
            RECONCILE._json_scalars(text)
    assert RECONCILE._invalid_json_defects({"data_json": "NaN"}, ("data_json",)) == [
        "invalid_json:data_json"
    ]


def test_comparable_values_keep_distinguishable_states_apart():
    # Compare the ENCODED form, which is what _comparable_row actually uses:
    # the tagged structures still contain Python values, where 1 == True.
    def encode(kind, value):
        return json.dumps(
            RECONCILE._comparable_value(kind, value),
            sort_keys=True, default=RECONCILE._encode_exact,
        )

    assert encode(RECONCILE.JSON, None) != encode(RECONCILE.JSON, "null")
    assert encode(RECONCILE.JSON, '{"f": 1}') != encode(RECONCILE.JSON, '{"f": true}')
    assert encode(RECONCILE.BOOL, 1) != encode(RECONCILE.INT, 1)
    # JSON numbers are parsed losslessly: json.loads would make both 0.1.
    assert encode(RECONCILE.JSON, "0.1") != \
        encode(RECONCILE.JSON, "0.10000000000000001")
    # ... but trailing-zero noise is the SAME jsonb number, not a conflict.
    assert encode(RECONCILE.JSON, "0.10") == encode(RECONCILE.JSON, "0.1")
    # Nested, not only scalar.
    assert encode(RECONCILE.JSON, '{"a":[{"b":0.1}]}') != \
        encode(RECONCILE.JSON, '{"a":[{"b":0.10000000000000001}]}')
    # The JSON literal null is the text "null" and stays distinct from SQL NULL.
    assert RECONCILE._normalize(RECONCILE.JSON, "null") == "null"
    assert RECONCILE._normalize(RECONCILE.JSON, None) is None
    assert RECONCILE._insert_value(RECONCILE.JSON, "null") == "null"
    assert RECONCILE._insert_value(RECONCILE.JSON, None) is None
    # And the row-level encoder, which is the real comparison surface.
    left = RECONCILE._comparable_row("app_session_events", {
        "session_id": "s", "seq": 1, "turn_id": None, "type": "message",
        "data_json": '{"f": 1}', "created_at": 1.0,
    })
    right = RECONCILE._comparable_row("app_session_events", {
        "session_id": "s", "seq": 1, "turn_id": None, "type": "message",
        "data_json": '{"f": true}', "created_at": 1.0,
    })
    assert left != right
    assert left != right


@requires_database
def test_a_non_boolean_legacy_flag_is_reported_never_coerced(source, target):
    """bool(2) is True, so coercion alone would certify 2 equal to TRUE."""
    session = source.session()
    source.approval(session["session_id"], decided=2)
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert receipt["tables"]["app_approvals"]["blocked_reasons"] == {
        "non_boolean_flag:decided": 1
    }
    assert receipt["inserted"]["app_approvals"] == 0


@requires_database
def test_json_null_data_is_backfillable_and_not_a_null_violation(source, target):
    """'null'::jsonb satisfies data_json NOT NULL; SQL NULL does not."""
    session = source.session()
    source.event(session["session_id"], seq=1, data_json="null")
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert receipt["tables"]["app_session_events"]["blocked_reasons"] == {}
    assert receipt["inserted"]["app_session_events"] == 1
    assert RECONCILE.reconcile(
        sqlite_path=source.path, mode="parity"
    )["reconciled"] is True

    source.raw("UPDATE session_events SET data_json = NULL WHERE session_id = ?",
               (session["session_id"],))
    blocked = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
    assert blocked["tables"]["app_session_events"]["conflicting_count"] == 1


@requires_database
def test_a_source_that_moves_mid_run_is_detected_not_certified(source, monkeypatch):
    """The two snapshots are not one atomic read.

    The app can commit a legacy write after the SQLite snapshot and fail before
    its PostgreSQL mirror, leaving a source-only row that neither half of the
    comparison contains. Re-reading the source under the target transaction
    turns that silent false pass into a reported failure.
    """
    session = source.session()
    RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert RECONCILE.reconcile(
        sqlite_path=source.path, mode="parity"
    )["reconciled"] is True

    original = RECONCILE._postgres_snapshot
    fired = {"count": 0}

    def snapshot_then_write(connection):
        result = original(connection)
        if fired["count"] == 0:
            fired["count"] = 1
            # Stands in for the live app committing to SQLite mid-run.
            source.event(session["session_id"], seq=1)
        return result

    monkeypatch.setattr(RECONCILE, "_postgres_snapshot", snapshot_then_write)
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
    assert receipt["source_stable"] is False
    assert receipt["reconciled"] is False


@requires_database
def test_an_event_whose_parent_exists_only_in_the_target_is_not_inserted(
    source, target
):
    """A matching opaque session_id is not proof of ownership.

    If SQLite holds an event for session `s` but no session row for `s`, and
    PostgreSQL holds a target-only session `s` belonging to another tenant,
    filing the event under it would invent a parent the source never claimed.
    """
    orphan_parent = _unique("target-only-session")
    other_tenant = _unique("other-tenant")
    with target.transaction() as conn:
        conn.execute(
            "INSERT INTO app_sessions (session_id, tenant_id, drawing_id, status,"
            " created_at, updated_at, last_seq) VALUES (%s,%s,%s,'active',1.0,1.0,0)",
            (orphan_parent, other_tenant, _unique("other-drawing")),
        )
    source.raw(
        "INSERT INTO session_events (session_id,seq,turn_id,type,data_json,created_at)"
        " VALUES (?,?,?,?,?,?)",
        (orphan_parent, 1, "turn-x", "message", json.dumps({"a": 1}), 1.0),
    )
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert receipt["tables"]["app_session_events"]["blocked_reasons"] == {
        "orphan_event": 1
    }
    assert receipt["inserted"]["app_session_events"] == 0
    assert receipt["reconciled"] is False
    assert _rows(target, "app_session_events", session_id=orphan_parent) == []


@requires_database
def test_a_jsonb_string_is_not_certified_equal_to_a_jsonb_boolean(source, target):
    """psycopg decodes JSONB '"true"' to the Python str "true".

    Feeding that back through _json_value -- which exists to parse SQLite TEXT --
    re-parses it into the boolean True, collapsing two different JSONB values.
    """
    session = source.session()
    source.event(session["session_id"], seq=1, data_json=json.dumps(True))
    RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert RECONCILE.reconcile(
        sqlite_path=source.path, mode="parity"
    )["reconciled"] is True

    with target.transaction() as conn:
        # The JSON *string* "true", not the JSON boolean true.
        conn.execute(
            "UPDATE app_session_events SET data_json = %s::jsonb WHERE session_id = %s",
            (json.dumps("true"), session["session_id"]),
        )
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
    assert receipt["tables"]["app_session_events"]["conflicting_count"] == 1
    assert receipt["reconciled"] is False


@requires_database
@pytest.mark.parametrize(
    "source_json,target_json",
    [
        ("0.10000000000000001", "0.1"),
        ('{"a": [{"b": 0.10000000000000001}]}', '{"a": [{"b": 0.1}]}'),
    ],
    ids=["scalar", "nested"],
)
def test_json_numeric_precision_is_not_collapsed(
    source, target, source_json, target_json
):
    """PostgreSQL stores JSONB numbers as arbitrary-precision numeric.

    json.loads decodes every JSON number to a binary float, so 0.1 and
    0.10000000000000001 both become Python 0.1 and would certify equal.
    """
    session = source.session()
    source.event(session["session_id"], seq=1, data_json=source_json)
    RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")

    # The backfill itself must not have rewritten the number.
    stored = _rows(target, "app_session_events", session_id=session["session_id"])[0]
    assert RECONCILE.reconcile(
        sqlite_path=source.path, mode="parity"
    )["reconciled"] is True, f"round-tripped away from {source_json}: {stored}"

    with target.transaction() as conn:
        conn.execute(
            "UPDATE app_session_events SET data_json = %s::jsonb WHERE session_id = %s",
            (target_json, session["session_id"]),
        )
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
    assert receipt["tables"]["app_session_events"]["conflicting_count"] == 1
    assert receipt["reconciled"] is False


@requires_database
def test_unparseable_json_is_reported_not_thrown(source, target):
    """The insert passes JSON text through verbatim, so a non-JSON source value
    would fail at INSERT time. Report it as unbackfillable instead."""
    session = source.session()
    source.event(session["session_id"], seq=1, data_json="{not json at all")
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert receipt["tables"]["app_session_events"]["blocked_reasons"] == {
        "invalid_json:data_json": 1
    }
    assert receipt["inserted"]["app_session_events"] == 0
    assert receipt["reconciled"] is False


@requires_database
def test_type_drift_on_a_row_present_in_both_stores_is_a_conflict(source, target):
    """The raw-type defect codes only run over source-only rows, so the
    COMPARISON itself must not coerce, or a shared row drifts undetected."""
    session = source.session()
    RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert RECONCILE.reconcile(
        sqlite_path=source.path, mode="parity"
    )["reconciled"] is True

    # SQLite is dynamically typed; the target holds BIGINT 0.
    source.raw("UPDATE sessions SET last_seq = 0.5 WHERE session_id = ?",
               (session["session_id"],))
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
    assert receipt["tables"]["app_sessions"]["conflicting_count"] == 1
    assert receipt["reconciled"] is False


@requires_database
def test_a_shared_session_violating_the_last_seq_invariant_fails_parity(
    source, target
):
    """Both stores holding the SAME broken state is still broken.

    seq is allocated as last_seq+1 in one transaction, so a consistent store
    satisfies last_seq == max(seq, 0). A shared session that violates it
    reconciles happily and then collides on the first turn after the flip.
    """
    session = source.session()
    source.event(session["session_id"], seq=1)
    RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert RECONCILE.reconcile(
        sqlite_path=source.path, mode="parity"
    )["reconciled"] is True

    # Drift BOTH stores to the same wrong value, so nothing else can catch it.
    source.raw("UPDATE sessions SET last_seq = 0 WHERE session_id = ?",
               (session["session_id"],))
    with target.transaction() as conn:
        conn.execute("UPDATE app_sessions SET last_seq = 0 WHERE session_id = %s",
                     (session["session_id"],))
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
    assert receipt["tables"]["app_sessions"]["conflicting_count"] == 0
    assert receipt["tables"]["app_sessions"]["invariant_reasons"] == {
        "last_seq_mismatch": 1
    }
    assert receipt["reconciled"] is False


@requires_database
def test_text_in_a_real_column_is_reported_never_coerced(source, target):
    """SQLite is dynamically typed: a REAL column can hold the TEXT "1_0".

    Python's float() accepts digit separators and returns 10.0, identical to a
    target DOUBLE PRECISION 10.0 -- while the legacy runtime still reads a
    string there and session_store._shadow_equal would reject the pair.
    """
    session = source.session()
    source.raw("UPDATE sessions SET created_at = '1_0' WHERE session_id = ?",
               (session["session_id"],))
    stored = None
    with RECONCILE._legacy_connection(source.path) as conn:
        stored = conn.execute(
            "SELECT typeof(created_at), created_at FROM sessions WHERE session_id = ?",
            (session["session_id"],),
        ).fetchone()
    assert stored[0] == "text" and stored[1] == "1_0", stored

    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert "non_numeric:created_at" in \
        receipt["tables"]["app_sessions"]["blocked_reasons"]
    assert receipt["inserted"]["app_sessions"] == 0
    assert receipt["reconciled"] is False
    assert _rows(target, "app_sessions", session_id=session["session_id"]) == []


def test_a_string_never_encodes_as_a_float():
    """The comparison half of the same defect, for a row present in both."""
    numeric = RECONCILE._comparable_value(RECONCILE.FLOAT, 10.0)
    assert RECONCILE._comparable_value(RECONCILE.FLOAT, "1_0") != numeric
    assert RECONCILE._comparable_value(RECONCILE.FLOAT, "10.0") != numeric
    assert RECONCILE._comparable_value(RECONCILE.FLOAT, True) != numeric
    # An integer in a REAL column IS the same number and must still match.
    assert RECONCILE._comparable_value(RECONCILE.FLOAT, 10) == numeric


@requires_database
def test_a_fractional_integer_is_reported_never_truncated(source, target):
    """SQLite is dynamically typed. int(3.5) is 3, which would compare equal to
    a target BIGINT 3 and certify a genuine difference as clean."""
    session = source.session()
    source.raw("UPDATE sessions SET last_seq = 3.5 WHERE session_id = ?",
               (session["session_id"],))
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert "non_integral:last_seq" in receipt["tables"]["app_sessions"]["blocked_reasons"]
    assert receipt["inserted"]["app_sessions"] == 0
    assert _rows(target, "app_sessions", session_id=session["session_id"]) == []


@requires_database
def test_a_racing_target_write_is_never_reported_as_reconciled(source, target):
    """A row that lands in PostgreSQL between the analysis and the INSERT.

    ON CONFLICT DO NOTHING must leave the app's row exactly as written, and the
    post-insert re-analysis must not then call the run clean when the two
    disagree.
    """
    session = source.session(status="active")
    original = RECONCILE._insert_snapshot
    fired = {"count": 0}

    def race_then_insert(connection, snapshot):
        if fired["count"] == 0:
            fired["count"] = 1
            # A separate transaction, committed before ours inserts.
            with target.transaction() as other:
                other.execute(
                    "INSERT INTO app_sessions (session_id, tenant_id, drawing_id,"
                    " status, created_at, updated_at, last_seq)"
                    " VALUES (%s,%s,%s,'closed',777.0,777.0,0)"
                    " ON CONFLICT DO NOTHING",
                    (session["session_id"], session["tenant_id"],
                     session["drawing_id"]),
                )
        return original(connection, snapshot)

    RECONCILE._insert_snapshot = race_then_insert
    try:
        try:
            receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
        except Exception:
            # A serialization failure is an acceptable loud outcome; the
            # forbidden outcome is a quiet success over a disagreeing row.
            return
    finally:
        RECONCILE._insert_snapshot = original

    stored = _rows(target, "app_sessions", session_id=session["session_id"])[0]
    assert stored["status"] == "closed", "the racing writer's row was overwritten"
    assert stored["created_at"] == 777.0
    assert receipt["reconciled"] is False


@requires_database
def test_an_empty_source_against_a_populated_target_withholds_a_clean_exit(
    source, target, capsys
):
    """The shape a DESTROYED source takes reconciles trivially.

    Every target row is an expected target-only row, nothing is missing, and
    the command would exit 0 having proven only that the empty set is a subset.
    That is exactly the state a deploy leaves wherever the legacy store is
    task-local, which is where this command is most likely to be run first.
    """
    RECONCILE._ensure_source_schema(source.path)
    tenant = _unique("empty-src")
    with target.transaction() as conn:
        conn.execute(
            "INSERT INTO app_sessions (session_id, tenant_id, drawing_id, status,"
            " created_at, updated_at, last_seq) VALUES (%s,%s,%s,'active',1.0,1.0,0)",
            (_unique("survivor"), tenant, _unique("drawing")),
        )

    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
    # The set comparison itself is still clean; that is the point.
    assert receipt["reconciled"] is True
    assert receipt["empty_source_populated_target"] is True

    def run(*extra):
        rc = RECONCILE.main(["--mode", "parity", "--sqlite", str(source.path), *extra])
        captured = capsys.readouterr()
        return SimpleNamespace(returncode=rc, stdout=captured.out, stderr=captured.err)

    refused = run()
    assert refused.returncode == 1, refused.stdout + refused.stderr
    assert "NOT" in refused.stderr and "cutover receipt" in refused.stderr

    # An operator who knows the source is legitimately empty can say so.
    allowed = run("--allow-empty-source")
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr
    assert json.loads(allowed.stdout)["empty_source_populated_target"] is True


@requires_database
def test_an_empty_source_and_an_empty_target_still_pass(source, monkeypatch):
    """The flag must NOT be needed for a genuinely fresh pair.

    The guard is deliberately global rather than tenant-scoped -- on a real
    store the whole source matters -- so a shared test database always has rows
    from sibling tests. The target is emptied at the snapshot seam instead of by
    TRUNCATE, which would be destructive to those siblings.
    """
    RECONCILE._ensure_source_schema(source.path)
    empty = {table: [] for table in RECONCILE.TABLE_COLUMNS}
    monkeypatch.setattr(RECONCILE, "_postgres_snapshot", lambda _c: dict(empty))

    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="parity")
    assert receipt["reconciled"] is True
    assert receipt["empty_source_populated_target"] is False, (
        "a fresh pair must not be treated as a destroyed source"
    )
    assert receipt["source_counts"] == {t: 0 for t in RECONCILE.TABLE_COLUMNS}
    assert receipt["target_counts"] == {t: 0 for t in RECONCILE.TABLE_COLUMNS}

    # And the CLI layer, which is what an operator and a gate actually see.
    # Called IN-PROCESS rather than through subprocess on purpose: the guard
    # lives in main(), and only an in-process call inherits the stubbed empty
    # target above. Asserting the receipt alone would stay green through a
    # regression that refused every empty source at the exit-code layer.
    assert RECONCILE.main(
        ["--mode", "parity", "--sqlite", str(source.path)]
    ) == 0, "a genuinely fresh pair must exit 0 without --allow-empty-source"


@requires_database
def test_backfill_also_refuses_a_clean_exit_on_an_empty_source(source, target, capsys):
    """The guard must not be parity-only.

    A backfill against a destroyed source inserts nothing and would otherwise
    report success, which is the same manufactured receipt in the other mode.
    """
    RECONCILE._ensure_source_schema(source.path)
    with target.transaction() as conn:
        conn.execute(
            "INSERT INTO app_sessions (session_id, tenant_id, drawing_id, status,"
            " created_at, updated_at, last_seq) VALUES (%s,%s,%s,'active',1.0,1.0,0)",
            (_unique("survivor"), _unique("tenant"), _unique("drawing")),
        )

    def run(*extra):
        rc = RECONCILE.main(["--mode", "backfill", "--sqlite", str(source.path), *extra])
        captured = capsys.readouterr()
        return SimpleNamespace(returncode=rc, stdout=captured.out, stderr=captured.err)

    refused = run()
    assert refused.returncode == 1, refused.stdout + refused.stderr
    assert "cutover receipt" in refused.stderr
    receipt = json.loads(refused.stdout)
    assert receipt["inserted_total"] == 0
    assert receipt["empty_source_populated_target"] is True

    allowed = run("--allow-empty-source")
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr


@requires_database
def test_a_database_error_exits_two_not_one(source, tmp_path):
    """Exit 1 means 'parity failed' and gates a flip, so a driver failure must
    not borrow it. psycopg errors are not OSError/RuntimeError/sqlite3.Error."""
    source.session()
    environment = dict(os.environ)
    environment["DATABASE_URL"] = (
        "postgresql://postgres:postgres@127.0.0.1:59999/leaf_absent"
    )
    # Same script, argv and script-dir sys.path in a separate process; only the
    # real pool's default acquisition timeout drops from 30 s to 1 s so the
    # unreachable port fails fast through the identical PoolTimeout path.
    proc = subprocess.run(
        [sys.executable, "-c", _BOUNDED_POOL_RUNNER, str(RECONCILE_PATH), "--mode", "parity",
         "--sqlite", str(source.path)],
        capture_output=True, text=True, env=environment,
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "sessions authority reconciliation failed" in proc.stderr


_BOUNDED_POOL_RUNNER = """
import os, runpy, sys
import psycopg_pool
class _BoundedPool(psycopg_pool.ConnectionPool):
    def __init__(self, *args, timeout=0.25, **kwargs):
        super().__init__(*args, timeout=timeout, **kwargs)
psycopg_pool.ConnectionPool = _BoundedPool
script = os.path.abspath(sys.argv[1])
sys.argv = sys.argv[1:]
sys.path[0] = os.path.dirname(script)
runpy.run_path(script, run_name="__main__")
"""


# --------------------------------------------------------------------------- #
# live: NOT NULL and CHECK constraints the legacy schema does not carry
# --------------------------------------------------------------------------- #
@requires_database
def test_null_in_a_target_not_null_column_is_reported(source, target):
    session = source.session()
    source.raw("UPDATE sessions SET created_at = NULL WHERE session_id = ?",
               (session["session_id"],))
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert receipt["tables"]["app_sessions"]["blocked_reasons"] == {
        "null_violation:created_at": 1
    }
    assert receipt["inserted"]["app_sessions"] == 0
    assert receipt["reconciled"] is False


@requires_database
def test_consumed_without_a_decision_is_reported(source, target):
    """app_approvals carries CHECK (NOT consumed OR decided); SQLite does not."""
    session = source.session()
    source.approval(session["session_id"], decided=0, approved=None, consumed=1)
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    assert receipt["tables"]["app_approvals"]["blocked_reasons"] == {
        "consumed_without_decision": 1
    }
    assert receipt["inserted"]["app_approvals"] == 0
    assert "CHECK (NOT consumed OR decided)" in SESSIONS_MIGRATION


# --------------------------------------------------------------------------- #
# live: command line contract
# --------------------------------------------------------------------------- #
@requires_database
def test_cli_exit_codes_distinguish_pass_failure_and_error(source, tmp_path):
    session = source.session()
    source.event(session["session_id"])

    def run(mode: str, path: Path):
        return subprocess.run(
            [sys.executable, str(RECONCILE_PATH), "--mode", mode, "--sqlite", str(path)],
            capture_output=True, text=True, env=dict(os.environ),
        )

    failed = run("parity", source.path)
    assert failed.returncode == 1
    receipt = json.loads(failed.stdout)
    assert receipt["reconciled"] is False
    assert receipt["tables"]["app_sessions"]["source_only_count"] == 1

    assert run("backfill", source.path).returncode == 0
    passed = run("parity", source.path)
    assert passed.returncode == 0
    assert json.loads(passed.stdout)["reconciled"] is True

    unreadable = run("parity", tmp_path / "absent.db")
    assert unreadable.returncode == 2
    assert "sessions authority reconciliation failed" in unreadable.stderr


@requires_database
def test_receipt_never_discloses_tenant_or_payload_values(source):
    session = source.session()
    source.event(session["session_id"], seq=0, data_json=json.dumps({"secret": "leak"}))
    source.approval(session["session_id"], params_json=json.dumps({"token": "leak"}))
    receipt = RECONCILE.reconcile(sqlite_path=source.path, mode="backfill")
    encoded = json.dumps(receipt)
    assert "leak" not in encoded
    assert source.tenant not in encoded
    assert session["drawing_id"] not in encoded


class BaselineFake:
    """Only observation methods exist; any attempted mutation raises."""

    def __init__(self):
        self.calls = []
        self.values = {
            "deployment": {
                "task_definition": "arn:aws:ecs:us-east-1:123456789012:task-definition/app:98",
                "revision": 98, "image_digest": "sha256:" + "a" * 64,
                "tasks": ["arn:aws:ecs:us-east-1:123456789012:task/one"],
            },
            "configuration": {
                name: {"value": "legacy", "source": "image_default"}
                for name in RECONCILE.BASELINE_SELECTORS
            },
            "storage": {"path": "/data/state/sessions.db", "file_system": "fs-123",
                        "access_point": "fsap-123", "mount": "/data", "root_directory": "/"},
            "postgres": {
                "host": "db.example.internal", "database": "leaf", "schema": "public",
                "user": "leaf_app", "migrations": sorted(
                    p.name for p in (ROOT / "platform" / "migrations").glob("*.sql")
                ),
                "grants": {table: dict.fromkeys(("SELECT", "INSERT", "UPDATE", "DELETE"), True)
                           for table in RECONCILE.BASELINE_TABLES},
                "schema_usage": True, "pool_max_size": 4,
            },
            "backup": {"identity": "arn:aws:backup:us-east-1:123456789012:recovery-point/one",
                       "time": "2026-01-01T00:00:00+00:00"},
        }
        self.values["configuration"]["SESSIONS_DB"] = {
            "value": "/data/state/sessions.db", "source": "task_definition",
        }

    def __getattr__(self, name):
        assert name in self.values, f"non-observation call: {name}"

        def observe():
            self.calls.append(name)
            return json.loads(json.dumps(self.values[name]))

        return observe


def _baseline_cli(monkeypatch, tmp_path, fake, expected=None, extra=()):
    monkeypatch.setattr(RECONCILE, "LiveBaselineProvider", lambda **kwargs: fake)
    output = tmp_path / "baseline-receipt.json"
    argv = ["--mode", "baseline", "--cluster", "production", "--receipt", str(output), *extra]
    if expected is not None:
        expected_path = tmp_path / "expected.json"
        expected_path.write_text(json.dumps(expected), encoding="utf-8")
        argv += ["--expected", str(expected_path)]
    return RECONCILE.main(argv), output


def test_baseline_writes_credential_free_receipt(monkeypatch, tmp_path):
    fake = BaselineFake()
    code, output = _baseline_cli(monkeypatch, tmp_path, fake)
    assert code == 0
    text = output.read_text(encoding="utf-8")
    receipt = json.loads(text)
    assert receipt["matched"] is True
    assert all(field["observed_at"] for field in receipt["observations"].values())
    assert not re.search(r"(?i)password[=:]|secret[=:]|token[=:]|postgresql://|AKIA[0-9A-Z]{16}", text)
    # A provider accidentally returning its connection URL must fail, not echo it.
    fake.values["postgres"]["host"] = "postgresql://user:very-private@db/leaf"
    code, _ = _baseline_cli(monkeypatch, tmp_path, fake)
    assert code == 2
    assert "very-private" not in output.read_text(encoding="utf-8")


def test_baseline_stable_hash(monkeypatch):
    first = RECONCILE.baseline(provider=BaselineFake())
    second = RECONCILE.baseline(provider=BaselineFake())
    assert first["identity_hash"] == second["identity_hash"]
    fake = BaselineFake()
    fake.values["deployment"]["image_digest"] = "sha256:" + "b" * 64
    assert RECONCILE.baseline(provider=fake)["identity_hash"] != first["identity_hash"]


@pytest.mark.parametrize(("path", "mount"), [
    (r"C:\Users\x\AppData\Local\Temp\pytest-1\fence.json", r"C:\Users\x\AppData\Local\Temp"),
    ("C:\\Users\\x\\Temp\\" + "a" * 80 + "\\secret-token\\sessions.db", r"C:\Users\x\Temp"),
    (r"\\server\share\state\sessions.db", r"\\server\share"),
    ("/tmp/" + "a" * 80 + "/sessions.db", "/tmp"),
])
def test_baseline_filesystem_paths_are_portable(path, mount):
    fake = BaselineFake()
    fake.values["configuration"]["SESSIONS_DB"]["value"] = path
    fake.values["storage"].update(path=path, mount=mount)
    receipt = RECONCILE.baseline(provider=fake)
    assert receipt["matched"]
    assert receipt["observations"]["storage"]["value"]["path"] == path


@pytest.mark.parametrize("value", [
    "postgresql://user:secret@host/db", "a" * 40,
    "password=private", "token=private", "AKIA" + "A" * 16,
    r"C:\Users\x\secret@sessions.db",
])
@pytest.mark.parametrize("field", ["configuration", "storage", "postgres"])
def test_baseline_paths_do_not_admit_credentials(field, value):
    fake = BaselineFake()
    if field == "configuration":
        fake.values[field]["SESSIONS_DB"]["value"] = value
    elif field == "storage":
        fake.values[field]["path"] = value
    else:
        fake.values[field]["host"] = value
    with pytest.raises(RECONCILE.BaselineError):
        RECONCILE._baseline_validate(field, fake.values[field])


@pytest.mark.parametrize("value", [
    "C:relative.db", "relative.db", r"C:\state\..\sessions.db",
    "/state/../sessions.db", "file:///tmp/sessions.db", "C:\\state\\sessions.db\n",
])
@pytest.mark.parametrize("field", ["configuration", "storage"])
def test_baseline_path_fields_reject_nonabsolute_or_unsafe_paths(field, value):
    selected = BaselineFake().values[field]
    if field == "configuration":
        selected["SESSIONS_DB"]["value"] = value
    else:
        selected["path"] = value
    with pytest.raises(RECONCILE.BaselineError):
        RECONCILE._baseline_validate(field, selected)


@pytest.mark.parametrize("field", ["mount", "root_directory"])
def test_baseline_storage_path_fields_reject_credentials(field):
    value = BaselineFake().values["storage"]
    value[field] = "postgresql://user:secret@host/db"
    with pytest.raises(RECONCILE.BaselineError):
        RECONCILE._baseline_validate("storage", value)


def test_baseline_storage_path_remains_inside_mount():
    value = BaselineFake().values["storage"]
    value.update(path=r"C:\data-other\sessions.db", mount=r"C:\data")
    with pytest.raises(RECONCILE.BaselineError, match="storage"):
        RECONCILE._baseline_validate("storage", value)


def test_baseline_missing_grant_fails(monkeypatch, tmp_path, capsys):
    fake = BaselineFake()
    fake.values["postgres"]["grants"]["app_sessions"]["INSERT"] = False
    code, output = _baseline_cli(monkeypatch, tmp_path, fake)
    assert code == 2
    assert not output.exists()
    assert "postgres.grants" in capsys.readouterr().err


def test_baseline_revision_mismatch_fails(monkeypatch, tmp_path, capsys):
    fake = BaselineFake()
    expected = json.loads(json.dumps(fake.values))
    expected.update(rpo=100_000_000, rto=600)
    expected["deployment"]["revision"] = 99
    code, output = _baseline_cli(monkeypatch, tmp_path, fake, expected)
    assert code == 1
    assert "deployment.revision" in capsys.readouterr().err
    assert "deployment.revision" in json.loads(output.read_text())["mismatches"]


def test_baseline_selector_from_image_default():
    receipt = RECONCILE.baseline(provider=BaselineFake())
    selected = receipt["observations"]["configuration"]["value"]
    assert selected["LEAF_SESSIONS_STORE"] == {"value": "legacy", "source": "image_default"}
    assert selected["LEAF_SESSION_ANNEX_STORE"] == {"value": "legacy", "source": "image_default"}


def test_baseline_live_configuration_reads_digest_bound_image_defaults(monkeypatch):
    from io import BytesIO
    import urllib.request

    blob = json.dumps({"config": {"Env": [
        "LEAF_SESSIONS_STORE=legacy", "LEAF_SESSION_ANNEX_STORE=legacy",
        "SESSIONS_DB=/image/sessions.db", "UNRELATED_SECRET=do-not-disclose",
    ]}}).encode()
    blob_digest = "sha256:" + hashlib.sha256(blob).hexdigest()
    manifest = json.dumps({"config": {"digest": blob_digest}})
    digest = "sha256:" + hashlib.sha256(manifest.encode()).hexdigest()

    class ReadOnlyECR:
        def batch_get_image(self, **kwargs):
            assert kwargs["imageIds"] == [{"imageDigest": digest}]
            return {"images": [{"imageManifest": manifest}]}

        def get_download_url_for_layer(self, **kwargs):
            assert kwargs["layerDigest"] == blob_digest
            return {"downloadUrl": "https://example.invalid/config"}

    def download(url, timeout):
        assert timeout <= 10
        return BytesIO(blob)

    monkeypatch.setattr(urllib.request, "urlopen", download)
    provider = RECONCILE.LiveBaselineProvider(
        cluster="production", service="leaf-platform", container="app", region="us-east-1",
    )
    provider._deployment = {"image_digest": digest}
    provider.app = {"image": "123456789012.dkr.ecr.us-east-1.amazonaws.com/app:mutable",
                    "environment": [{"name": "SESSIONS_DB", "value": "/data/state/sessions.db"}]}
    monkeypatch.setattr(provider, "_client", lambda service: ReadOnlyECR())
    selected = provider.configuration()
    assert selected["LEAF_SESSIONS_STORE"] == {"value": "legacy", "source": "image_default"}
    assert selected["LEAF_SESSION_ANNEX_STORE"] == {"value": "legacy", "source": "image_default"}
    assert selected["SESSIONS_DB"]["source"] == "task_definition"
    assert "do-not-disclose" not in json.dumps(selected)


def test_baseline_timeout_fails(monkeypatch, tmp_path, capsys):
    class ExpiredQueue:
        def __init__(self, **kwargs):
            pass

        def put(self, value):
            pass

        def get(self, timeout):
            assert 0 < timeout <= 10
            raise RECONCILE.queue.Empty

    monkeypatch.setattr(RECONCILE.queue, "Queue", ExpiredQueue)
    code, output = _baseline_cli(monkeypatch, tmp_path, BaselineFake())
    assert code == 2
    assert not output.exists()
    assert "timeout" in capsys.readouterr().err


def test_baseline_no_writes(monkeypatch, tmp_path):
    fake = BaselineFake()

    def forbidden(*args, **kwargs):
        pytest.fail("baseline invoked a reconciliation/migration helper")

    for name in ("reconcile", "_ensure_source_schema", "_session_store", "default_sqlite_path"):
        monkeypatch.setattr(RECONCILE, name, forbidden)
    code, output = _baseline_cli(monkeypatch, tmp_path, fake, extra=("--allow-empty-source",))
    assert code == 0
    assert fake.calls == ["deployment", "configuration", "storage", "postgres", "backup", "deployment"]
    assert list(tmp_path.iterdir()) == [output]


def test_baseline_revision_race_fails():
    fake = BaselineFake()
    original = fake.deployment

    def racing():
        result = original()
        if fake.calls.count("deployment") > 1:
            result["revision"] = 99
        return result

    fake.deployment = racing
    with pytest.raises(RECONCILE.BaselineError, match="deployment: changed"):
        RECONCILE.baseline(provider=fake)


@pytest.mark.parametrize("field", ["storage", "postgres", "backup"])
def test_baseline_unreadable_fails_without_provider_error_values(field):
    fake = BaselineFake()

    def unreadable():
        raise RuntimeError("password=do-not-disclose")

    setattr(fake, field, unreadable)
    with pytest.raises(RECONCILE.BaselineError, match=field + ": unreadable") as error:
        RECONCILE.baseline(provider=fake)
    assert "do-not-disclose" not in str(error.value)


# --------------------------------------------------------------------------- #
# Annex backfill. Recording cases run without PostgreSQL; the same behavioral
# cases also use the existing explicit-DATABASE_URL/target integration harness.
# The fake verifies emitted SQL and transaction rollback, not PostgreSQL SQL
# execution or catalog semantics. The live parametrization supplies that proof.
# --------------------------------------------------------------------------- #
_ANNEX_COLUMNS = {
    "app_session_checkpoints": (
        "checkpoint_id", "session_id", "tenant_id", "drawing_id",
        "drawing_version", "transcript_seq", "label", "created_at",
    ),
    "app_session_policies": ("session_id", "tenant_id", "policy", "updated_at"),
}
_ANNEX_KEYS = {"app_session_checkpoints": "checkpoint_id", "app_session_policies": "session_id"}


class AnnexSource:
    def __init__(self, source, *, prebuilt: bool = False):
        self.source = source
        self.path = source.path
        self.parent = source.session()
        if not prebuilt:
            with source._fast_conn() as conn:
                conn.execute(
                    "CREATE TABLE session_checkpoints (checkpoint_id TEXT PRIMARY KEY,"
                    " session_id TEXT, tenant_id TEXT, drawing_id TEXT, drawing_version TEXT,"
                    " transcript_seq INTEGER, label TEXT, created_at REAL)"
                )
                conn.execute(
                    "CREATE TABLE session_policies (session_id TEXT PRIMARY KEY,"
                    " tenant_id TEXT NOT NULL, policy TEXT NOT NULL, updated_at REAL)"
                )

    def checkpoint(self, **overrides):
        row = dict(zip(_ANNEX_COLUMNS["app_session_checkpoints"], (
            _unique("checkpoint"), self.parent["session_id"], self.source.tenant,
            "drawing-\u2600", "007.20", 2**53 + 1, "unchanged \u00e9\nlabel",
            float.fromhex("0x1.a24c65e000001p+30"),
        )))
        row.update(overrides)
        self.source._insert("session_checkpoints", row)
        return row

    def policy(self, **overrides):
        row = dict(zip(_ANNEX_COLUMNS["app_session_policies"], (
            self.parent["session_id"], self.source.tenant, "plan_first",
            float.fromhex("0x1.a24c65e000003p+30"),
        )))
        row.update(overrides)
        self.source._insert("session_policies", row)
        return row


@pytest.fixture
def annex_source(tmp_path, _annex_source_template):
    return AnnexSource(Source(tmp_path / "sessions.db", template=_annex_source_template), prebuilt=True)


class _AnnexResult:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class AnnexRecordingDb:
    """Small transactional recording stand-in, following session_annex_store.

    Catalog answers are literal migration expectations, independent of the
    implementation's manifest. Unexpected SQL fails rather than returning an
    empty response that could disguise a missing comparison or write.
    """
    def __init__(self):
        self.rows = {t: {} for t in _ANNEX_COLUMNS}
        self.statements = []
        self.acquisitions = 0
        self.rollbacks = 0
        self.read_only = False

    def get_pool(self):
        return self

    @contextmanager
    def connection(self, *, timeout):
        assert 0 < timeout <= 5
        self.acquisitions += 1
        yield self

    @contextmanager
    def transaction(self):
        before = deepcopy(self.rows)
        try:
            yield self
        except Exception:
            self.rows = before
            self.rollbacks += 1
            raise

    def execute(self, sql, params=()):
        sql = " ".join(sql.split())
        self.statements.append((sql, params))
        if sql.startswith("SET TRANSACTION"):
            self.read_only = "READ ONLY" in sql
            return _AnnexResult()
        if sql.startswith(("SET LOCAL", "LOCK TABLE")):
            return _AnnexResult()
        if "FROM information_schema.columns" in sql:
            rows = []
            for table, columns in _ANNEX_COLUMNS.items():
                for name in columns:
                    kind = ("double precision" if name in ("created_at", "updated_at")
                            else "bigint" if name == "transcript_seq" else "text")
                    nullable = name in ("drawing_id", "drawing_version", "label", "updated_at")
                    rows.append({"table_name": table, "column_name": name, "data_type": kind,
                                 "is_nullable": "YES" if nullable else "NO"})
            return _AnnexResult(rows)
        if "FROM pg_constraint" in sql:
            rows = []
            for table, key in _ANNEX_KEYS.items():
                rows.append({"table_name": table, "contype": "p", "convalidated": True,
                             "definition": f"PRIMARY KEY ({key})", "columns": [key]})
                check = ("CHECK ((transcript_seq >= 0))" if key == "checkpoint_id" else
                         "CHECK ((policy = ANY (ARRAY['confirm_all'::text,"
                         " 'auto_approve_reads'::text, 'plan_first'::text])))")
                rows.append({"table_name": table, "contype": "c", "convalidated": True,
                             "definition": check, "columns": ["transcript_seq" if key == "checkpoint_id" else "policy"]})
            return _AnnexResult(rows)
        if sql.startswith("SELECT current_database()"):
            return _AnnexResult([{"database": "test", "schema": "public", "role": "test-role"}])
        match = re.search(r"FROM (app_session_checkpoints|app_session_policies) WHERE", sql)
        if match:
            table = match[1]
            if "AS bounded_annex" in sql:
                assert f"WHERE {_ANNEX_KEYS[table]} = ANY(%s)" in sql
                assert "OVER () AS batch_bytes" in sql
                keys = params[-1]
                assert len(keys) <= 500
                rows = [self.rows[table][key] for key in keys if key in self.rows[table]]
                sizes = [sum(len(str(v).encode("utf-8")) for v in row.values()
                             if v is not None) for row in rows]
                total = sum(size * 16 + 4096 for size in sizes)
                return _AnnexResult([
                    dict({c: (v if total <= params[0] or c == _ANNEX_KEYS[table] else None)
                          for c, v in row.items()}, byte_length=size, batch_bytes=total)
                    for row, size in zip(rows, sizes)])
            row = self.rows[table].get(params[0])
            if row is None:
                return _AnnexResult()
            if "AS byte_length" in sql:
                size = sum(len(str(v).encode("utf-8")) for v in row.values() if v is not None)
                return _AnnexResult([{"byte_length": size}])
            assert sql.startswith("SELECT " + ",".join(_ANNEX_COLUMNS[table]))
            return _AnnexResult([dict(row)])
        match = re.match(r"INSERT INTO (app_session_checkpoints|app_session_policies) \(([^)]+)\)", sql)
        if match:
            assert not self.read_only, "dry run emitted a write"
            table = match[1]
            assert tuple(match[2].split(",")) == _ANNEX_COLUMNS[table]
            assert "ON CONFLICT" not in sql and "UPDATE" not in sql
            width = len(_ANNEX_COLUMNS[table])
            assert len(params) % width == 0
            for start in range(0, len(params), width):
                row = dict(zip(_ANNEX_COLUMNS[table], params[start:start + width]))
                key = row[_ANNEX_KEYS[table]]
                assert key not in self.rows[table], "duplicate insert must not be hidden"
                self.rows[table][key] = row
            return _AnnexResult()
        raise AssertionError(f"unexpected annex SQL: {sql}")


@pytest.fixture(params=["recording", pytest.param("postgres", marks=requires_database)])
def annex_target(request, monkeypatch):
    if request.param == "postgres":
        return request.getfixturevalue("target")
    database = AnnexRecordingDb()
    monkeypatch.setattr(RECONCILE, "_platform_db", lambda: database)
    return database


def _annex_stored(database, table, row):
    key = _ANNEX_KEYS[table]
    if isinstance(database, AnnexRecordingDb):
        found = database.rows[table].get(row[key])
        return [] if found is None else [dict(found)]
    return _rows(database, table, **{key: row[key]})


def _annex_seed(database, table, row):
    with database.transaction() as connection:
        connection.execute(f"INSERT INTO {table} ({','.join(_ANNEX_COLUMNS[table])})"
                           f" VALUES ({','.join('%s' for _ in row)})", tuple(row.values()))


def test_annex_mapping(annex_source, annex_target):
    manifests = RECONCILE._annex_manifests()
    assert {m.target_table: m.columns for m in manifests} == _ANNEX_COLUMNS
    assert {m.target_table: m.primary_key for m in manifests} == _ANNEX_KEYS
    assert [m.source_table for m in manifests] == ["session_checkpoints", "session_policies"]
    with pytest.raises(AttributeError):
        manifests[0].primary_key = "tenant_id"
    with pytest.raises(TypeError):
        manifests[0].column_constraints[0] = "mutable"
    checkpoint = annex_source.checkpoint()
    nullable_checkpoint = annex_source.checkpoint(drawing_id=None, drawing_version=None, label=None)
    policy = annex_source.policy()
    nullable_policy = annex_source.policy(session_id=_unique("orphan-null-policy"), updated_at=None)
    receipt = RECONCILE.reconcile_annex(sqlite_path=annex_source.path, apply=True)
    assert receipt["success"], receipt
    assert receipt["inserted_total"] == 4
    assert set(receipt["schema_identities"]) == {"sqlite", "postgres"}
    for table, expected in [("app_session_checkpoints", checkpoint),
                            ("app_session_checkpoints", nullable_checkpoint),
                            ("app_session_policies", policy), ("app_session_policies", nullable_policy)]:
        actual = _annex_stored(annex_target, table, expected)
        assert actual == [expected]
        timestamp = "created_at" if table == "app_session_checkpoints" else "updated_at"
        if expected[timestamp] is not None:
            assert struct.pack(">d", actual[0][timestamp]) == struct.pack(">d", expected[timestamp])


@pytest.mark.parametrize("table,overrides", [
    ("checkpoint", {"checkpoint_id": None}), ("checkpoint", {"session_id": None}),
    ("checkpoint", {"tenant_id": None}), ("checkpoint", {"transcript_seq": None}),
    ("checkpoint", {"created_at": None}), ("checkpoint", {"transcript_seq": -1}),
    ("checkpoint", {"transcript_seq": 1.25}), ("checkpoint", {"created_at": float("inf")}),
    ("checkpoint", {"created_at": float("nan")}), ("checkpoint", {"created_at": "not-a-time"}),
    ("checkpoint", {"label": "nul\x00label"}), ("checkpoint", {"drawing_version": b"blob"}),
    ("policy", {"policy": "invalid-policy"}), ("policy", {"updated_at": float("-inf")}),
])
def test_annex_constraints(annex_source, annex_target, table, overrides):
    valid = annex_source.checkpoint(checkpoint_id=_unique("a-valid"))
    getattr(annex_source, table)(**overrides)
    before = annex_source.path.read_bytes()
    receipt = RECONCILE.reconcile_annex(sqlite_path=annex_source.path, apply=True)
    assert not receipt["success"] and receipt["inserted_total"] == 0
    assert sum(t["invalid"] for t in receipt["tables"].values()) == 1
    assert sum(t["scanned"] for t in receipt["tables"].values()) == 2
    assert _annex_stored(annex_target, "app_session_checkpoints", valid) == []
    assert annex_source.path.read_bytes() == before
    if isinstance(annex_target, AnnexRecordingDb):
        assert annex_target.acquisitions == 0


def test_annex_orphan(annex_source, annex_target):
    missing_parent = _unique("missing-parent")
    checkpoint = annex_source.checkpoint(session_id=missing_parent)
    policy = annex_source.policy(session_id=missing_parent)
    receipt = RECONCILE.reconcile_annex(sqlite_path=annex_source.path, apply=True)
    assert receipt["success"], receipt
    for table, row in [("app_session_checkpoints", checkpoint), ("app_session_policies", policy)]:
        assert receipt["tables"][table]["orphan"] == 1
        assert receipt["tables"][table]["invalid"] == 0
        assert _annex_stored(annex_target, table, row) == [row]


def test_annex_retry(annex_source, annex_target):
    annex_source.checkpoint()
    annex_source.policy()
    first = RECONCILE.reconcile_annex(sqlite_path=annex_source.path, apply=True)
    second = RECONCILE.reconcile_annex(sqlite_path=annex_source.path, apply=True)
    assert first["success"] and second["success"], (first, second)
    assert first["inserted_total"] == 2 and second["inserted_total"] == 0
    assert first["source_digest"] == second["source_digest"]
    for entry in second["tables"].values():
        assert entry["scanned"] == entry["equal"] == 1
        assert entry["insert"] == entry["conflict"] == 0


@pytest.mark.parametrize("table,column", [
    ("app_session_checkpoints", "tenant_id"), ("app_session_checkpoints", "created_at"),
    ("app_session_policies", "tenant_id"), ("app_session_policies", "updated_at"),
])
def test_annex_collision(annex_source, annex_target, table, column):
    fresh = annex_source.checkpoint(checkpoint_id=_unique("a-fresh"))
    checkpoint = annex_source.checkpoint(checkpoint_id=_unique("z-collision"))
    policy = annex_source.policy()
    expected = checkpoint if table == "app_session_checkpoints" else policy
    incumbent = dict(expected)
    incumbent[column] = (_unique("different-tenant") if column == "tenant_id" else
                         math.nextafter(incumbent[column], math.inf))
    _annex_seed(annex_target, table, incumbent)
    receipt = RECONCILE.reconcile_annex(sqlite_path=annex_source.path, apply=True)
    assert not receipt["success"] and receipt["inserted_total"] == 0
    assert receipt["tables"][table]["conflict"] == 1
    assert receipt["tables"][table]["key_samples"]["conflict"][0]["columns"] == [column]
    assert _annex_stored(annex_target, table, expected) == [incumbent]
    assert _annex_stored(annex_target, "app_session_checkpoints", fresh) == []
    other_table, other_row = (("app_session_policies", policy) if table == "app_session_checkpoints"
                              else ("app_session_checkpoints", checkpoint))
    assert _annex_stored(annex_target, other_table, other_row) == []
    assert incumbent["tenant_id"] not in json.dumps(receipt)


def test_annex_bounds_oversized_source(annex_source, annex_target, monkeypatch):
    # Lower the budget to exercise the exact same prefetch guard cheaply.
    checkpoint = annex_source.checkpoint(label="x" * 80000)
    monkeypatch.setattr(RECONCILE, "_ANNEX_MAX_BYTES", 2 * 1024 * 1024)
    statements = []
    real_connect = sqlite3.connect

    class TracedConnection(sqlite3.Connection):
        def execute(self, sql, params=()):
            statements.append(sql)
            return super().execute(sql, params)

    def readonly_connect(path, **kwargs):
        assert path.endswith("?mode=ro") and kwargs["uri"] is True
        return real_connect(path, factory=TracedConnection, **kwargs)

    monkeypatch.setattr(RECONCILE.sqlite3, "connect", readonly_connect)
    receipt = RECONCILE.reconcile_annex(sqlite_path=annex_source.path, apply=True)
    assert not receipt["success"] and "oversized" in receipt["error"]
    assert receipt["inserted_total"] == 0
    assert receipt["failure_key"] == {
        "table": "app_session_checkpoints", "side": "sqlite",
        "key_sha256": hashlib.sha256(checkpoint["checkpoint_id"].encode()).hexdigest(),
    }
    assert not any(sql.startswith("SELECT checkpoint_id,session_id,") for sql in statements)
    assert _annex_stored(annex_target, "app_session_checkpoints", checkpoint) == []


def test_annex_bounds_oversized_target(annex_source, annex_target, monkeypatch):
    checkpoint = annex_source.checkpoint(label="small")
    incumbent = dict(checkpoint, label="x" * 80000)
    _annex_seed(annex_target, "app_session_checkpoints", incumbent)
    monkeypatch.setattr(RECONCILE, "_ANNEX_MAX_BYTES", 2 * 1024 * 1024)
    receipt = RECONCILE.reconcile_annex(sqlite_path=annex_source.path, apply=True)
    assert not receipt["success"] and "oversized" in receipt["error"]
    assert receipt["inserted_total"] == 0
    assert _annex_stored(annex_target, "app_session_checkpoints", checkpoint) == [incumbent]
    if isinstance(annex_target, AnnexRecordingDb):
        assert not any(sql.startswith("SELECT checkpoint_id,session_id,") for sql, _ in annex_target.statements)


def test_annex_bounds_deadline_rolls_back_insert(annex_source, annex_target, monkeypatch):
    checkpoint = annex_source.checkpoint()
    policy = annex_source.policy()
    clock = [RECONCILE.time.monotonic()]
    real_execute = RECONCILE._annex_execute
    inserts = []

    def expire_after_insert(connection, deadline, sql, params=()):
        result = real_execute(connection, deadline, sql, params)
        if sql.startswith("INSERT INTO"):
            inserts.append(sql)
            clock[0] += RECONCILE._ANNEX_DEADLINE_SECONDS + 1
        return result

    monkeypatch.setattr(RECONCILE.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(RECONCILE, "_annex_execute", expire_after_insert)
    receipt = RECONCILE.reconcile_annex(sqlite_path=annex_source.path, apply=True)
    assert len(inserts) == 1, receipt
    assert not receipt["success"] and "deadline" in receipt["error"]
    assert receipt["inserted_total"] == 0
    assert all(e["inserted"] == 0 for e in receipt["tables"].values())
    assert _annex_stored(annex_target, "app_session_checkpoints", checkpoint) == []
    assert _annex_stored(annex_target, "app_session_policies", policy) == []


@pytest.mark.parametrize("flags", [
    ["--production"], ["--production", "--apply"],
    ["--production", "--signed-card", "card.json"],
    ["--production", "--apply", "--signed-card", "card.json"],
])
def test_annex_prod_guard(flags, tmp_path, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("production guard touched a store or runtime helper")

    for name in ("_platform_db", "_session_store", "default_sqlite_path", "_annex_manifests", "reconcile_annex"):
        monkeypatch.setattr(RECONCILE, name, forbidden)
    monkeypatch.setattr(RECONCILE.sqlite3, "connect", forbidden)
    output = tmp_path / "receipt.json"
    assert RECONCILE.main(["--mode", "backfill", "--scope", "annex", "--receipt", str(output)] + flags) == 2
    assert not output.exists()
    message = capsys.readouterr().err
    assert "production" in message
    assert "later step" in message if "--apply" in flags and "--signed-card" in flags else "requires" in message


def test_annex_dry_run(annex_source, annex_target, tmp_path, monkeypatch, capsys):
    equal = annex_source.checkpoint()
    missing = annex_source.checkpoint(session_id=_unique("orphan-session"))
    policy = annex_source.policy()
    _annex_seed(annex_target, "app_session_checkpoints", equal)
    before = annex_source.path.read_bytes()

    def forbidden(*args, **kwargs):
        pytest.fail("annex called a runtime/initialization helper")

    for name in ("_session_store", "_legacy_connection", "_ensure_source_schema", "default_sqlite_path"):
        monkeypatch.setattr(RECONCILE, name, forbidden)
    monkeypatch.setenv("SESSIONS_DB", str(annex_source.path))
    output = tmp_path / "receipt.json"
    assert RECONCILE.main(["--mode", "backfill", "--scope", "annex", "--receipt", str(output)]) == 0
    captured = capsys.readouterr()
    receipt = json.loads(output.read_text())
    assert json.loads(captured.out) == receipt
    assert receipt["dry_run"] and receipt["success"] and receipt["inserted_total"] == 0
    checkpoint_counts = receipt["tables"]["app_session_checkpoints"]
    assert {k: checkpoint_counts[k] for k in ("scanned", "insert", "equal", "conflict", "invalid", "orphan")} == {
        "scanned": 2, "insert": 1, "equal": 1, "conflict": 0, "invalid": 0, "orphan": 1,
    }
    assert receipt["tables"]["app_session_policies"]["insert"] == 1
    assert annex_source.path.read_bytes() == before
    assert _annex_stored(annex_target, "app_session_checkpoints", equal) == [equal]
    assert _annex_stored(annex_target, "app_session_checkpoints", missing) == []
    assert _annex_stored(annex_target, "app_session_policies", policy) == []
    assert equal["label"] not in captured.out and equal["tenant_id"] not in captured.out
    again = RECONCILE.reconcile_annex(sqlite_path=annex_source.path)
    assert again["source_digest"] == receipt["source_digest"]
    if isinstance(annex_target, AnnexRecordingDb):
        assert annex_target.read_only
        assert sum(sql.startswith("INSERT INTO") for sql, _ in annex_target.statements) == 1  # fixture seed only
        assert not any(sql.startswith("LOCK TABLE") for sql, _ in annex_target.statements)


def test_annex_missing_column_does_not_bootstrap(annex_source, monkeypatch, tmp_path, capsys):
    annex_source.source.raw("ALTER TABLE session_checkpoints DROP COLUMN label")
    before = annex_source.path.read_bytes()

    def forbidden():
        pytest.fail("invalid source acquired PostgreSQL")

    monkeypatch.setattr(RECONCILE, "_platform_db", forbidden)
    output = tmp_path / "receipt.json"
    assert RECONCILE.main(["--mode", "backfill", "--scope", "annex", "--apply",
                           "--sqlite", str(annex_source.path), "--receipt", str(output)]) == 2
    receipt = json.loads(output.read_text())
    assert "missing manifest columns" in receipt["error"]
    assert receipt["inserted_total"] == 0
    assert annex_source.path.read_bytes() == before
    assert "missing manifest columns" in capsys.readouterr().out


def test_annex_missing_source_is_not_created(tmp_path):
    source = tmp_path / "absent.db"
    receipt = RECONCILE.reconcile_annex(sqlite_path=source)
    assert not receipt["success"] and not source.exists()


def test_annex_receipt_cannot_overwrite_source(annex_source, capsys):
    before = annex_source.path.read_bytes()
    assert RECONCILE.main(["--mode", "backfill", "--scope", "annex", "--apply",
                           "--sqlite", str(annex_source.path), "--receipt", str(annex_source.path)]) == 2
    assert "must not overwrite" in capsys.readouterr().err
    assert annex_source.path.read_bytes() == before


def test_annex_bounded_key_samples(annex_source, monkeypatch):
    database = AnnexRecordingDb()
    monkeypatch.setattr(RECONCILE, "_platform_db", lambda: database)
    for _ in range(RECONCILE._KEY_SAMPLE_LIMIT + 5):
        annex_source.checkpoint(transcript_seq=-1)
    receipt = RECONCILE.reconcile_annex(sqlite_path=annex_source.path, apply=True)
    entry = receipt["tables"]["app_session_checkpoints"]
    assert entry["invalid"] == entry["scanned"] == RECONCILE._KEY_SAMPLE_LIMIT + 5
    assert len(entry["key_samples"]["invalid"]) == RECONCILE._KEY_SAMPLE_LIMIT
    assert all(s["columns"] == ["transcript_seq"] for s in entry["key_samples"]["invalid"])
    assert database.acquisitions == 0


def test_annex_orphan_without_parent_table(annex_source, annex_target):
    checkpoint = annex_source.checkpoint()
    annex_source.source.raw("DROP TABLE sessions")
    receipt = RECONCILE.reconcile_annex(sqlite_path=annex_source.path, apply=True)
    assert receipt["success"], receipt
    assert receipt["tables"]["app_session_checkpoints"]["orphan"] == 1
    assert receipt["schema_identities"]["sqlite"]["sessions"] is None
    assert _annex_stored(annex_target, "app_session_checkpoints", checkpoint) == [checkpoint]


def test_annex_dry_run_conflict_counts(annex_source, annex_target):
    fresh = annex_source.checkpoint()
    conflict = annex_source.checkpoint()
    incumbent = dict(conflict, tenant_id=_unique("incumbent-tenant"))
    _annex_seed(annex_target, "app_session_checkpoints", incumbent)
    before = annex_source.path.read_bytes()
    receipt = RECONCILE.reconcile_annex(sqlite_path=annex_source.path)
    assert receipt["dry_run"] and not receipt["success"]
    counts = receipt["tables"]["app_session_checkpoints"]
    assert counts["scanned"] == 2 and counts["insert"] == counts["conflict"] == 1
    assert counts["equal"] == counts["invalid"] == receipt["inserted_total"] == 0
    assert annex_source.path.read_bytes() == before
    assert _annex_stored(annex_target, "app_session_checkpoints", fresh) == []
    assert _annex_stored(annex_target, "app_session_checkpoints", conflict) == [incumbent]


@pytest.mark.parametrize("defect", ["missing_column", "type", "nullable", "primary_key", "check", "foreign_key"])
def test_annex_target_schema_refuses_drift(annex_source, monkeypatch, defect):
    annex_source.checkpoint()
    database = AnnexRecordingDb()
    original = database.execute

    def drift(sql, params=()):
        result = original(sql, params)
        if "FROM information_schema.columns" in sql:
            for row in result.rows:
                if row["column_name"] == "created_at":
                    if defect == "missing_column":
                        result.rows.remove(row)
                    elif defect == "type":
                        row["data_type"] = "real"
                    elif defect == "nullable":
                        row["is_nullable"] = "YES"
                    break
        if "FROM pg_constraint" in sql:
            for row in result.rows:
                if row["table_name"] == "app_session_checkpoints":
                    if defect == "primary_key" and row["contype"] == "p":
                        row["columns"] = ["checkpoint_id", "tenant_id"]
                    elif defect == "check" and row["contype"] == "c":
                        row["definition"] = "CHECK ((transcript_seq >= 0 OR transcript_seq < 0))"
            if defect == "foreign_key":
                result.rows.append({"table_name": "app_session_checkpoints", "contype": "f",
                                    "convalidated": True, "definition": "FOREIGN KEY (session_id)",
                                    "columns": ["session_id"]})
        return result

    monkeypatch.setattr(database, "execute", drift)
    monkeypatch.setattr(RECONCILE, "_platform_db", lambda: database)
    receipt = RECONCILE.reconcile_annex(sqlite_path=annex_source.path, apply=True)
    assert not receipt["success"] and receipt["inserted_total"] == 0
    assert database.rollbacks == 1
    assert not any(sql.startswith("INSERT INTO") for sql, _ in database.statements)


def test_annex_ordered_keyset_and_default_receipt(annex_source, monkeypatch, tmp_path, capsys):
    for key in ("z", "a", "m"):
        annex_source.checkpoint(checkpoint_id=key)
    database = AnnexRecordingDb()
    monkeypatch.setattr(RECONCILE, "_platform_db", lambda: database)
    real_connect = sqlite3.connect
    statements = []

    class TracedConnection(sqlite3.Connection):
        def execute(self, sql, params=()):
            statements.append((sql, params))
            return super().execute(sql, params)

    def readonly_connect(path, **kwargs):
        assert path.endswith("?mode=ro") and kwargs["uri"]
        return real_connect(path, factory=TracedConnection, **kwargs)

    monkeypatch.setattr(RECONCILE.sqlite3, "connect", readonly_connect)
    monkeypatch.chdir(tmp_path)
    assert RECONCILE.main(["--mode", "backfill", "--scope", "annex", "--sqlite", str(annex_source.path)]) == 0
    receipt = json.loads((tmp_path / "annex-backfill-receipt.json").read_text())
    assert receipt["dry_run"] and receipt["inserted_total"] == 0
    assert json.loads(capsys.readouterr().out) == receipt
    full_reads = [(sql, params) for sql, params in statements if sql.startswith("SELECT checkpoint_id,session_id,")]
    assert [params for _, params in full_reads] == [("a", "m", "z")] * 2
    assert all("COLLATE BINARY IN (?,?,?)" in sql for sql, _ in full_reads)
    assert any("AND checkpoint_id COLLATE BINARY > ?" in sql and
               "ORDER BY checkpoint_id COLLATE BINARY LIMIT 500" in sql for sql, _ in statements)
    assert not any("OFFSET" in sql or re.search(r"SELECT\s+\*", sql) for sql, _ in statements)
    assert not any(sql.startswith("INSERT INTO") for sql, _ in database.statements)


def test_annex_1201_rows_use_three_batches_and_two_source_passes(annex_source, monkeypatch):
    template = annex_source.checkpoint(checkpoint_id="key-0000")
    columns = _ANNEX_COLUMNS["app_session_checkpoints"]
    with sqlite3.connect(annex_source.path) as source:
        source.executemany(
            f"INSERT INTO session_checkpoints ({','.join(columns)})"
            f" VALUES ({','.join('?' for _ in columns)})",
            [tuple(dict(template, checkpoint_id=f"key-{i:04d}")[c] for c in columns)
             for i in range(1, 1201)])
    manifest = RECONCILE._annex_manifests()[0]
    deadline = RECONCILE.time.monotonic() + 60
    with sqlite3.connect(annex_source.path) as source:
        source.row_factory = sqlite3.Row
        batches = list(RECONCILE._annex_batches(source, manifest, deadline))
    assert [len(batch) for batch in batches] == [500, 500, 201]
    assert [r["checkpoint_id"] for batch in batches for r in batch] == [
        f"key-{i:04d}" for i in range(1201)]

    database = AnnexRecordingDb()
    monkeypatch.setattr(RECONCILE, "_platform_db", lambda: database)
    reads = []
    execute = RECONCILE._annex_source_execute

    def recording_source(source, deadline, sql, params=()):
        if sql.startswith("SELECT checkpoint_id,session_id,"):
            reads.append(params)
        return execute(source, deadline, sql, params)

    monkeypatch.setattr(RECONCILE, "_annex_source_execute", recording_source)
    receipt = RECONCILE.reconcile_annex(sqlite_path=annex_source.path, apply=True)
    assert receipt["success"], receipt
    assert receipt["inserted_total"] == 1201
    assert [len(keys) for keys in reads] == [500, 500, 201] * 2
    lookups = [(sql, params) for sql, params in database.statements if "AS bounded_annex" in sql]
    inserts = [(sql, params) for sql, params in database.statements if sql.startswith("INSERT INTO")]
    assert [len(params[-1]) for _, params in lookups] == [500, 500, 201]
    assert [len(params) // len(columns) for _, params in inserts] == [500, 500, 201]
    assert sum(sql.startswith("SET LOCAL statement_timeout") for sql, _ in database.statements) == 1
    assert sum(sql.startswith("SET LOCAL lock_timeout") for sql, _ in database.statements) == 1

    # A missing first-batch row must not be inserted before conflicts in the
    # later batches have all been counted.
    del database.rows["app_session_checkpoints"]["key-0000"]
    for key in ("key-0500", "key-1200"):
        database.rows["app_session_checkpoints"][key]["label"] = "incumbent"
    database.statements.clear()
    receipt = RECONCILE.reconcile_annex(sqlite_path=annex_source.path, apply=True)
    assert not receipt["success"] and receipt["inserted_total"] == 0
    assert receipt["tables"]["app_session_checkpoints"]["conflict"] == 2
    assert receipt["tables"]["app_session_checkpoints"]["insert"] == 1
    assert "key-0000" not in database.rows["app_session_checkpoints"]
    assert not any(sql.startswith("INSERT INTO") for sql, _ in database.statements)


def test_annex_batch_byte_budget_cuts_before_row_limit(annex_source, monkeypatch):
    for i in range(5):
        annex_source.checkpoint(checkpoint_id=f"key-{i}", label="x" * 30000)
    monkeypatch.setattr(RECONCILE, "ANNEX_BATCH_BYTES", 2 * 1024 * 1024)
    with sqlite3.connect(annex_source.path) as source:
        source.row_factory = sqlite3.Row
        batches = list(RECONCILE._annex_batches(
            source, RECONCILE._annex_manifests()[0], RECONCILE.time.monotonic() + 60))
    assert [len(batch) for batch in batches] == [2, 2, 1]
    assert [r["checkpoint_id"] for batch in batches for r in batch] == [f"key-{i}" for i in range(5)]


def test_annex_target_batch_aggregate_guard_suppresses_payloads(annex_source, monkeypatch):
    database = AnnexRecordingDb()
    rows = [annex_source.checkpoint(checkpoint_id=f"key-{i}", label="x" * 30000)
            for i in range(3)]
    for row in rows:
        _annex_seed(database, "app_session_checkpoints", row)
    monkeypatch.setattr(RECONCILE, "ANNEX_BATCH_BYTES", 2 * 1024 * 1024)
    manifest = RECONCILE._annex_manifests()[0]
    for row in rows:
        RECONCILE._annex_size_guard(sum(len(str(v).encode()) for v in row.values() if v is not None))
    with pytest.raises(RECONCILE.AnnexError, match="buffer budget"):
        RECONCILE._annex_target_batch(database, manifest,
            [r["checkpoint_id"] for r in rows], RECONCILE.time.monotonic() + 60)
    assert sum("AS bounded_annex" in sql for sql, _ in database.statements) == 1


@pytest.mark.parametrize("failure", ["receipt", "exception"])
def test_annex_failed_run_preserves_previous_receipt(tmp_path, monkeypatch, capsys, failure):
    output = tmp_path / "receipt.json"
    previous = b'{"success":true,"previous":"receipt"}\n'
    output.write_bytes(previous)

    def fail(**kwargs):
        if failure == "exception":
            raise RuntimeError("private database error")
        return {"success": False, "error": "annex: invalid source rows; zero writes"}

    monkeypatch.setattr(RECONCILE, "reconcile_annex", fail)
    assert RECONCILE.main(["--mode", "backfill", "--scope", "annex", "--receipt", str(output)]) == 2
    assert output.read_bytes() == previous
    assert list(tmp_path.iterdir()) == [output]
    assert "private database error" not in capsys.readouterr().err


def test_annex_failure_after_insert_rolls_back_and_redacts(annex_source, annex_target, monkeypatch):
    checkpoint = annex_source.checkpoint()
    real_execute = RECONCILE._annex_execute
    inserts = []

    def fail_after_insert(connection, deadline, sql, params=()):
        result = real_execute(connection, deadline, sql, params)
        if sql.startswith("INSERT INTO"):
            inserts.append(sql)
            raise RuntimeError("postgresql://user:private-password@host/db")
        return result

    monkeypatch.setattr(RECONCILE, "_annex_execute", fail_after_insert)
    receipt = RECONCILE.reconcile_annex(sqlite_path=annex_source.path, apply=True)
    assert len(inserts) == 1, receipt
    assert not receipt["success"] and receipt["inserted_total"] == 0
    assert "private-password" not in json.dumps(receipt)
    assert _annex_stored(annex_target, "app_session_checkpoints", checkpoint) == []


def test_annex_unwritable_receipt_refuses_before_database(annex_source, tmp_path, monkeypatch, capsys):
    def forbidden(**kwargs):
        pytest.fail("apply ran without a writable receipt")

    monkeypatch.setattr(RECONCILE, "reconcile_annex", forbidden)
    assert RECONCILE.main(["--mode", "backfill", "--scope", "annex", "--apply",
                           "--sqlite", str(annex_source.path), "--receipt", str(tmp_path)]) == 2
    assert "receipt unavailable" in capsys.readouterr().err


@pytest.mark.parametrize("apply,card", [(False, None), (True, None), (False, Path("card")), (True, Path("card"))])
def test_annex_prod_guard_api(tmp_path, monkeypatch, apply, card):
    def forbidden(*args, **kwargs):
        pytest.fail("production API touched a store")

    monkeypatch.setattr(RECONCILE, "_annex_manifests", forbidden)
    monkeypatch.setattr(RECONCILE, "_platform_db", forbidden)
    monkeypatch.setattr(RECONCILE.sqlite3, "connect", forbidden)
    with pytest.raises(RECONCILE.AnnexError, match="later step" if apply and card else "requires"):
        RECONCILE.reconcile_annex(sqlite_path=tmp_path / "missing.db", apply=apply,
                                  production=True, signed_card=card)


# Full-history parity: the recording lane executes keyset queries against an
# in-memory SQL store; the requires_database lane executes the original SQL in
# PostgreSQL. Each live case gets a private schema because exact parity must
# see ALL target rows, including rows unrelated to this test's tenant.
class ParityRecordingDb:
    def __init__(self):
        self.specs = RECONCILE._parity_tables()
        self.store = sqlite3.connect(":memory:")
        self.store.row_factory = sqlite3.Row
        self.statements = []
        self.read_only = False
        self.info = SimpleNamespace(host="db.example.internal")
        for table, spec in self.specs.items():
            types = {RECONCILE.TEXT: "TEXT", RECONCILE.JSON: "TEXT", RECONCILE.FLOAT: "REAL",
                     RECONCILE.INT: "INTEGER", RECONCILE.BOOL: "INTEGER"}
            self.store.execute(f"CREATE TABLE {table} (" + ",".join(
                f"{c} {types[k]}" for c, k in spec["columns"].items()) +
                ", PRIMARY KEY (" + ",".join(spec["keys"]) + "))")

    def get_pool(self):
        return self

    @contextmanager
    def connection(self, *, timeout):
        assert 0 < timeout <= 5
        yield self

    @contextmanager
    def transaction(self):
        yield self

    def execute(self, sql, params=()):
        self.statements.append((sql, params))
        if sql.startswith("SET TRANSACTION"):
            assert sql == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            self.read_only = True
            return _AnnexResult()
        if sql.startswith("SET LOCAL"):
            return _AnnexResult()
        assert self.read_only, "parity read before READ ONLY transaction"
        if sql.startswith("SELECT current_database()"):
            return _AnnexResult([{"database": "leaf", "schema": "public", "username": "leaf_app"}])
        if "FROM information_schema.columns" in sql:
            types = {RECONCILE.TEXT: "text", RECONCILE.JSON: "jsonb", RECONCILE.FLOAT: "double precision",
                     RECONCILE.INT: "bigint", RECONCILE.BOOL: "boolean"}
            return _AnnexResult([{"table_name": t, "column_name": c,
                                  "data_type": "integer" if c == "turn_count" else types[k]}
                                 for t, s in self.specs.items() for c, k in s["columns"].items()])
        if "FROM pg_constraint" in sql:
            return _AnnexResult([{"table_name": t, "columns": list(s["keys"])}
                                 for t, s in self.specs.items()])
        assert sql.startswith("SELECT ") and "LIMIT 1" in sql
        translated = re.sub(r"octet_length\((\w+)::text\)", r"length(CAST(\1 AS BLOB))", sql)
        translated = re.sub(r"(\w+)::text", r"\1", translated)
        translated = translated.replace('COLLATE "C"', "COLLATE BINARY")
        translated = translated.replace("IS NOT DISTINCT FROM", "IS").replace("%s", "?")
        return self.store.execute(translated, params)

    def change(self, sql, params=()):
        self.store.execute(sql.replace("%s", "?").replace("::jsonb", ""), params)
        self.store.commit()

    def change_many(self, statements):
        for sql, params in statements:
            self.store.execute(sql.replace("%s", "?").replace("::jsonb", ""), params)
        self.store.commit()


class ParityPostgresDb:
    def __init__(self, database, schema):
        self.database, self.schema = database, schema
        self.statements = []

    def get_pool(self):
        return self

    @contextmanager
    def connection(self, *, timeout):
        with self.database.get_pool().connection(timeout=timeout) as connection:
            owner = self

            class Connection:
                @property
                def info(self):
                    return connection.info

                def transaction(self):
                    return connection.transaction()

                def execute(self, sql, params=()):
                    owner.statements.append((sql, params))
                    result = connection.execute(sql, params)
                    if sql.startswith("SET TRANSACTION"):
                        connection.execute(f'SET LOCAL search_path = "{owner.schema}"')
                    return result

            yield Connection()

    def change(self, sql, params=()):
        with self.database.transaction() as connection:
            connection.execute(f'SET LOCAL search_path = "{self.schema}"')
            connection.execute(sql, params)

    def change_many(self, statements):
        with self.database.transaction() as connection:
            connection.execute(f'SET LOCAL search_path = "{self.schema}"')
            for sql, params in statements:
                connection.execute(sql, params)


@pytest.fixture(scope="module")
def _parity_pg_schema():
    """Single private PostgreSQL schema reused across parity/reverse tests via TRUNCATE."""
    state: dict[str, object] = {}
    yield state
    schema = state.get("schema")
    database = state.get("database")
    if schema and database is not None:
        with database.transaction() as connection:
            connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


@pytest.fixture(params=["recording", pytest.param("postgres", marks=requires_database)])
def parity_target(request, monkeypatch, _parity_pg_schema):
    if request.param == "recording":
        database = ParityRecordingDb()
        monkeypatch.setattr(RECONCILE, "_platform_db", lambda: database)
        try:
            yield database
        finally:
            database.store.close()
        return
    target = request.getfixturevalue("target")
    tables = tuple(RECONCILE._parity_tables())
    schema = _parity_pg_schema.get("schema")
    if not schema:
        schema = "parity_" + uuid.uuid4().hex
        with target.transaction() as connection:
            parent = connection.execute("SELECT current_schema() AS schema").fetchone()["schema"]
            connection.execute(f'CREATE SCHEMA "{schema}"')
            for table in tables:
                connection.execute(f'CREATE TABLE "{schema}".{table} (LIKE "{parent}".{table} INCLUDING ALL)')
        _parity_pg_schema["schema"] = schema
        _parity_pg_schema["database"] = target
    database = ParityPostgresDb(target, schema)
    monkeypatch.setattr(RECONCILE, "_platform_db", lambda: database)
    try:
        yield database
    finally:
        with target.transaction() as connection:
            qualified = ", ".join(f'"{schema}".{table}' for table in tables)
            connection.execute(f"TRUNCATE TABLE {qualified} CASCADE")


def _parity_seed_statement(table, row):
    spec = RECONCILE._parity_tables()[table]
    columns = spec["columns"]
    values = tuple(bool(row[c]) if k == RECONCILE.BOOL and row[c] is not None else row[c]
                   for c, k in columns.items())
    marks = ",".join("%s::jsonb" if k == RECONCILE.JSON else "%s" for k in columns.values())
    return f"INSERT INTO {table} ({','.join(columns)}) VALUES ({marks})", values


def _parity_seed(database, table, row):
    sql, values = _parity_seed_statement(table, row)
    database.change(sql, values)


@pytest.fixture
def parity_stores(annex_source, parity_target):
    parent = annex_source.parent["session_id"]
    tenant = annex_source.source.tenant
    # Put two events in history: changing only seq=1 must still fail, even with
    # a matching latest event and a matching session last_seq.
    events = [
        {
            "session_id": parent, "seq": seq, "turn_id": _unique("turn"),
            "type": "message", "data_json": json.dumps({"z": 1, "a": {"nested": [1, 2]}}),
            "created_at": 1754500002.25,
        }
        for seq in (1, 2)
    ]
    approval = {
        "confirmation_id": _unique("confirmation"), "session_id": parent,
        "tenant_id": tenant, "turn_id": _unique("turn"), "tool": "write_file",
        "params_json": json.dumps({"path": "a.dwg"}), "capability": "drawing.write",
        "rationale": "because", "kind": "tool", "payload_json": None,
        "decided": 1, "approved": 1, "decided_by": "auth0|alice",
        "created_at": 1754500003.125, "expires_at": 1754500903.125, "consumed": 1,
    }
    checkpoint = dict(zip(_ANNEX_COLUMNS["app_session_checkpoints"], (
        _unique("checkpoint"), parent, tenant,
        "drawing-\u2600", "007.20", 2**53 + 1, "unchanged \u00e9\nlabel",
        float.fromhex("0x1.a24c65e000001p+30"),
    )))
    policy = dict(zip(_ANNEX_COLUMNS["app_session_policies"], (
        parent, tenant, "plan_first", float.fromhex("0x1.a24c65e000003p+30"),
    )))
    with annex_source.source._fast_conn() as connection:
        connection.row_factory = sqlite3.Row
        for table_name, row in (
            ("session_events", events[0]),
            ("session_events", events[1]),
            ("approvals", approval),
            ("session_checkpoints", checkpoint),
            ("session_policies", policy),
        ):
            cols = ",".join(row)
            marks = ",".join("?" for _ in row)
            connection.execute(f"INSERT INTO {table_name} ({cols}) VALUES ({marks})", tuple(row.values()))
        connection.execute(
            "UPDATE sessions SET last_seq = MAX(last_seq, ?) WHERE session_id = ?",
            (2, parent),
        )
        statements = []
        for table, spec in RECONCILE._parity_tables().items():
            for row in connection.execute(f"SELECT {','.join(spec['columns'])} FROM {spec['source']}"):
                statements.append(_parity_seed_statement(table, dict(row)))
    parity_target.change_many(statements)
    return annex_source, parity_target


def _parity_cli(source, tmp_path, capsys, *extra):
    output = tmp_path / "parity.json"
    code = RECONCILE.main(["--mode", "parity", "--scope", "all", "--require-exact",
                           "--sqlite", str(source.path), "--receipt", str(output), *extra])
    receipt = json.loads(output.read_text())
    assert json.loads(capsys.readouterr().out) == receipt
    return code, receipt


def test_parity_equal(parity_stores, tmp_path, capsys):
    source, database = parity_stores
    before = source.path.read_bytes()
    code, first = _parity_cli(source, tmp_path, capsys)
    assert code == 0 and first["success"] and first["exact_equal"], first
    code, second = _parity_cli(source, tmp_path, capsys)
    assert code == 0 and first["result_hash"] == second["result_hash"]
    assert len(first["tables"]) == 5
    for table, entry in first["tables"].items():
        assert entry["source_count"] == entry["target_count"] == (2 if table == "app_session_events" else 1)
        assert entry["source_digest"] == entry["target_digest"]
    assert source.path.read_bytes() == before
    assert any("REPEATABLE READ READ ONLY" in sql for sql, _ in database.statements)
    assert any("statement_timeout" in sql for sql, _ in database.statements)
    assert not any(re.match(r"INSERT|UPDATE|DELETE|CREATE|ALTER|LOCK", sql) for sql, _ in database.statements)


def test_old_event_drift(parity_stores, tmp_path, capsys):
    source, database = parity_stores
    database.change("UPDATE app_session_events SET data_json = %s::jsonb WHERE seq = 1", ('{"drift":"old"}',))
    code, receipt = _parity_cli(source, tmp_path, capsys)
    entry = receipt["tables"]["app_session_events"]
    assert code == 1 and entry["differing"] == 1
    assert entry["column_differences"]["data_json"] == 1
    key = {"session_id": source.parent["session_id"], "seq": 1}
    assert entry["key_samples"]["differing"] == [RECONCILE._parity_key_hash(RECONCILE._parity_tables()["app_session_events"], key)]
    assert "drift" not in json.dumps(receipt) and key["session_id"] not in json.dumps(receipt)


def test_target_extra(parity_stores, tmp_path, capsys):
    source, database = parity_stores
    row = {"session_id": "target-extra", "tenant_id": "extra-tenant", "policy": "confirm_all", "updated_at": None}
    _parity_seed(database, "app_session_policies", row)
    code, receipt = _parity_cli(source, tmp_path, capsys)
    entry = receipt["tables"]["app_session_policies"]
    assert code == 1 and entry["extra"] == 1 and entry["missing"] == 0
    assert entry["source_count"] == 1 and entry["target_count"] == 2
    assert entry["key_samples"]["extra"] == [RECONCILE._parity_key_hash(RECONCILE._parity_tables()["app_session_policies"], row)]


def test_source_extra(parity_stores, tmp_path, capsys):
    source, _ = parity_stores
    row = source.policy(session_id="source-extra")
    code, receipt = _parity_cli(source, tmp_path, capsys)
    entry = receipt["tables"]["app_session_policies"]
    assert code == 1 and entry["missing"] == 1 and entry["extra"] == 0
    assert entry["source_count"] == 2 and entry["target_count"] == 1
    assert entry["key_samples"]["missing"] == [RECONCILE._parity_key_hash(RECONCILE._parity_tables()["app_session_policies"], row)]


@pytest.mark.parametrize("table,column,value", [
    ("app_approvals", "consumed", False),
    ("app_session_policies", "policy", "confirm_all"),
    ("app_sessions", "active_turn_id", "previously-null"),
], ids=["consumed_drift", "annex_drift", "null_vs_value"])
def test_parity_column_drift(parity_stores, tmp_path, capsys, table, column, value):
    source, database = parity_stores
    database.change(f"UPDATE {table} SET {column} = %s", (value,))
    code, receipt = _parity_cli(source, tmp_path, capsys)
    entry = receipt["tables"][table]
    assert code == 1 and entry["differing"] == 1 and entry["invalid"] == 0
    assert entry["column_differences"][column] == 1
    assert len(entry["key_samples"]["differing"]) == 1


def test_timestamp_drift(parity_stores, tmp_path, capsys):
    source, database = parity_stores
    with sqlite3.connect(source.path) as connection:
        timestamp = connection.execute("SELECT created_at FROM session_checkpoints").fetchone()[0]
    database.change("UPDATE app_session_checkpoints SET created_at = %s", (math.nextafter(timestamp, math.inf),))
    code, receipt = _parity_cli(source, tmp_path, capsys)
    entry = receipt["tables"]["app_session_checkpoints"]
    assert code == 1 and entry["differing"] == 1 and entry["invalid"] == 0
    assert entry["column_differences"]["created_at"] == 1
    assert entry["source_digest"] != entry["target_digest"]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_nan_invalid(parity_stores, tmp_path, capsys, value):
    source, _ = parity_stores
    # SQLite converts a bound IEEE NaN into SQL NULL. It cannot be recovered as
    # NaN on read; the required timestamp check still rejects the stored NULL.
    source.source.raw("UPDATE session_checkpoints SET created_at = ?", (value,))
    code, receipt = _parity_cli(source, tmp_path, capsys)
    entry = receipt["tables"]["app_session_checkpoints"]
    assert code == 1 and entry["invalid"] == entry["source_invalid"] == 1
    assert entry["differing"] == entry["target_invalid"] == 0
    assert len(entry["key_samples"]["invalid"]) == 1


@pytest.mark.parametrize("stage", ["before_open", "mid_stream"])
def test_deadline_abort(parity_stores, tmp_path, capsys, monkeypatch, stage):
    source, _ = parity_stores
    real_merge = RECONCILE._parity_merge
    real_time = RECONCILE.time.monotonic
    offset = [0]

    def expired(*args):
        entry = real_merge(*args)
        offset[0] = RECONCILE._PARITY_DEADLINE_SECONDS + 1
        return entry

    if stage == "before_open":
        monkeypatch.setattr(RECONCILE, "_PARITY_DEADLINE_SECONDS", 0)
    else:
        monkeypatch.setattr(RECONCILE.time, "monotonic", lambda: real_time() + offset[0])
        monkeypatch.setattr(RECONCILE, "_parity_merge", expired)
    code, receipt = _parity_cli(source, tmp_path, capsys)
    assert code == 2 and not receipt["success"] and not receipt["completed"]
    assert receipt["result_hash"] is None and "deadline" in receipt["error"]


def _parity_unit_spec():
    return {"columns": {"id": RECONCILE.TEXT, "value": RECONCILE.JSON, "timestamp": RECONCILE.FLOAT},
            "keys": ("id",), "required": ("id", "value", "timestamp")}


def _parity_unit_merge(left, right):
    return RECONCILE._parity_merge("unit_table", _parity_unit_spec(), iter(left), iter(right), math.inf)


def test_parity_stream_merge_and_bounded_samples():
    def rows(start, end):
        for number in range(start, end):
            yield {"id": f"{number:04}", "value": "{}", "timestamp": 1.0}

    entry = _parity_unit_merge(rows(0, 31), rows(30, 62))
    assert entry["source_count"] == 31 and entry["target_count"] == 32
    assert entry["missing"] == 30 and entry["extra"] == 31
    assert entry["differing"] == entry["invalid"] == 0
    assert len(entry["key_samples"]["missing"]) == len(entry["key_samples"]["extra"]) == 20
    assert all(len(key) == 64 for samples in entry["key_samples"].values() for key in samples)


def test_parity_digest_stability_and_framing():
    left = [{"id": "a", "value": '{"b":1.00,"a":[null,true,"é"]}', "timestamp": 1.0}]
    right = [{"id": "a", "value": '{"a":[null,true,"\\u00e9"],"b":1e0}', "timestamp": 1.0}]
    first, second = _parity_unit_merge(left, right), _parity_unit_merge(left, right)
    assert first == second and first["source_digest"] == first["target_digest"]
    assert RECONCILE._parity_frame(b"ab") + RECONCILE._parity_frame(b"c") != RECONCILE._parity_frame(b"a") + RECONCILE._parity_frame(b"bc")
    # Pin the public framing independently of the row encoder.
    digest = hashlib.sha256(b"leaf.parity.table.v1\x00")

    def frame(value):
        return struct.pack(">Q", len(value)) + value

    digest.update(frame(b"unit_table"))
    for name, kind in ((b"id", b"text"), (b"value", b"json"), (b"timestamp", b"float")):
        digest.update(frame(name) + frame(kind))
    digest.update(frame(b"id"))
    digest.update(b"R" + frame(b"ta") + frame(b'j["obj",[["a",["arr",[["null"],["bool",true],["str","\\u00e9"]]]],["b",["num","1E0"]]]]') + frame(b"f" + struct.pack(">d", 1.0)))
    digest.update(b"E" + struct.pack(">Q", 1))
    assert first["source_digest"] == digest.hexdigest()


@pytest.mark.parametrize("kind,left,right,equal", [
    (RECONCILE.FLOAT, 1.0, math.nextafter(1.0, math.inf), False),
    (RECONCILE.FLOAT, 0.0, -0.0, False),
    (RECONCILE.INT, 2**53 + 1, 2**53, False),
    (RECONCILE.BOOL, 1, True, True),
    (RECONCILE.BOOL, 0, False, True),
    (RECONCILE.TEXT, "é", "e\u0301", False),
    (RECONCILE.TEXT, None, "", False),
    (RECONCILE.JSON, None, "null", False),
    (RECONCILE.JSON, "1", "true", False),
    (RECONCILE.JSON, '"true"', "true", False),
    (RECONCILE.JSON, "0.1", "0.10000000000000001", False),
    (RECONCILE.JSON, '{"x":0,"x":1}', '{"x":1.0}', True),
])
def test_parity_value_comparison_rules(kind, left, right, equal):
    a, valid_a = RECONCILE._parity_value(kind, left)
    b, valid_b = RECONCILE._parity_value(kind, right)
    assert valid_a and valid_b
    assert (a == b) is equal


@pytest.mark.parametrize("kind,value", [
    (RECONCILE.FLOAT, float("nan")), (RECONCILE.FLOAT, float("inf")),
    (RECONCILE.FLOAT, float("-inf")), (RECONCILE.FLOAT, "1.0"),
    (RECONCILE.INT, 1.5), (RECONCILE.INT, True), (RECONCILE.BOOL, 2),
    (RECONCILE.TEXT, b"text"), (RECONCILE.JSON, "NaN"),
    (RECONCILE.JSON, '{"x":Infinity}'), (RECONCILE.JSON, "not json"),
])
def test_parity_invalid_values_are_not_differences(kind, value):
    assert RECONCILE._parity_value(kind, value)[1] is False
    row = {"id": "bad", "value": "{}", "timestamp": float("nan")}
    entry = _parity_unit_merge([row], [row])
    assert entry["invalid"] == entry["source_invalid"] == entry["target_invalid"] == 1
    assert entry["differing"] == 0


def test_parity_reads_sqlite_ro_and_keysets_all_history(parity_stores, tmp_path, capsys, monkeypatch):
    source, database = parity_stores
    real_connect = sqlite3.connect
    statements = []

    class Connection(sqlite3.Connection):
        def execute(self, sql, params=()):
            statements.append((sql, params))
            return super().execute(sql, params)

    def readonly(path, **kwargs):
        assert path.endswith("?mode=ro") and kwargs["uri"]
        connection = real_connect(path, factory=Connection, **kwargs)
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE forbidden (id TEXT)")
        return connection

    monkeypatch.setattr(RECONCILE.sqlite3, "connect", readonly)
    code, receipt = _parity_cli(source, tmp_path, capsys)
    assert code == 0, receipt
    reads = [sql for sql, _ in statements if sql.startswith("SELECT ")]
    assert reads and all("LIMIT 1" in sql for sql in reads)
    assert any("rowid > ?" in sql for sql in reads)
    assert any("seq > ?" in sql for sql in reads)
    assert not any("OFFSET" in sql or "SELECT *" in sql for sql in reads)
    assert not any("OFFSET" in sql or "SELECT *" in sql for sql, _ in database.statements)


@pytest.mark.parametrize("side", ["source", "target"])
def test_parity_oversized_rejected_before_payload_fetch(parity_stores, tmp_path, capsys, monkeypatch, side):
    source, database = parity_stores
    if side == "source":
        source.source.raw("UPDATE session_checkpoints SET label = ?", ("x" * 1000,))
    else:
        database.change("UPDATE app_session_checkpoints SET label = %s", ("x" * 1000,))
    # Small enough for ordinary rows, too small for the label. The SQL CASE
    # guard and the client guard share the same injected bound.
    monkeypatch.setattr(RECONCILE, "_PARITY_MAX_BYTES", 2 * 1024 * 1024 + 256 * 1024)
    code, receipt = _parity_cli(source, tmp_path, capsys)
    assert code == 2 and not receipt["success"] and "oversized" in receipt["error"]
    if side == "target":
        assert not any(sql.startswith("SELECT checkpoint_id,session_id,") for sql, _ in database.statements)


def test_parity_null_primary_keys_are_not_skipped(annex_source, parity_target):
    annex_source.checkpoint(checkpoint_id=None)
    annex_source.checkpoint(checkpoint_id=None)
    receipt = RECONCILE.reconcile_parity(sqlite_path=annex_source.path)
    entry = receipt["tables"]["app_session_checkpoints"]
    assert receipt["completed"] and not receipt["success"]
    assert entry["source_count"] == entry["source_invalid"] == entry["invalid"] == 2


def test_parity_missing_source_is_not_created(tmp_path):
    path = tmp_path / "absent.db"
    receipt = RECONCILE.reconcile_parity(sqlite_path=path)
    assert not receipt["success"] and not receipt["completed"] and not path.exists()
    assert receipt["result_hash"] is None


def test_parity_schema_drift_and_errors_are_fail_closed(parity_stores, monkeypatch):
    source, database = parity_stores
    source.source.raw("ALTER TABLE session_checkpoints DROP COLUMN label")
    receipt = RECONCILE.reconcile_parity(sqlite_path=source.path)
    assert not receipt["success"] and not receipt["completed"]
    assert "missing columns" in receipt["error"]

    def unavailable():
        raise RuntimeError("postgresql://user:secret-token@host/db")

    monkeypatch.setattr(RECONCILE, "_platform_db", unavailable)
    receipt = RECONCILE.reconcile_parity(sqlite_path=source.path)
    assert not receipt["success"] and "secret-token" not in json.dumps(receipt)


def test_parity_receipt_cannot_overwrite_source(annex_source, capsys):
    before = annex_source.path.read_bytes()
    assert RECONCILE.main(["--mode", "parity", "--scope", "all", "--require-exact",
                           "--sqlite", str(annex_source.path), "--receipt", str(annex_source.path)]) == 2
    assert "must not overwrite" in capsys.readouterr().err
    assert annex_source.path.read_bytes() == before


# --------------------------------------------------------------------------- #
# Reverse: the recording cases run everywhere; postgres cases use DATABASE_URL.
# --------------------------------------------------------------------------- #
def _reverse_snapshot(source):
    with sqlite3.connect(source.path) as connection:
        connection.row_factory = sqlite3.Row
        return {table: [dict(row) for row in connection.execute(
            f"SELECT {','.join(spec['columns'])} FROM {spec['source']} ORDER BY {','.join(spec['keys'])}")]
            for table, spec in RECONCILE._parity_tables().items()}


def _reverse_plan(source, tmp_path):
    path = tmp_path / "reverse-plan.json"
    receipt = RECONCILE.reconcile_reverse(sqlite_path=source.path, plan_path=path)
    assert receipt["success"] and not receipt["applied"]
    return path, receipt


def _reverse_guards(source, plan, tmp_path):
    fake = BaselineFake()
    fake.values["configuration"]["SESSIONS_DB"]["value"] = str(source.path.resolve())
    fake.values["storage"].update(path=str(source.path.resolve()), mount=str(source.path.parent))
    fake.values["postgres"].update(json.loads(plan.read_text())["metadata"]["identities"]["postgres"])
    receipt = RECONCILE.baseline(provider=fake)
    baseline_path = tmp_path / "reverse-baseline.json"
    baseline_path.write_text(json.dumps(receipt))
    fence = tmp_path / "writers.fence"
    fence.write_text("0\n")
    return {"baseline_path": baseline_path, "fence_file": fence}


def _reverse_apply(source, plan, guards, **kwargs):
    return RECONCILE.reconcile_reverse(sqlite_path=source.path, plan_path=plan,
                                       apply=True, **guards, **kwargs)


@contextmanager
def _hold_test_fence_lock(path):
    """Independent OS lock contender, including on Windows unit hosts."""
    with path.open("a+b") as lock:
        if sys.platform == "win32":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)

            def release():
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release():
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        try:
            yield
        finally:
            release()


def test_reverse_windows_lock_uses_fixed_byte(monkeypatch):
    calls = []
    lock = SimpleNamespace(seek=lambda offset: calls.append(("seek", offset)), fileno=lambda: 42)
    windows = SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0,
                              locking=lambda *args: calls.append(args))
    monkeypatch.setitem(sys.modules, "msvcrt", windows)
    monkeypatch.setattr(sys, "platform", "win32")
    RECONCILE._reverse_fence_lock(lock)
    RECONCILE._reverse_fence_lock(lock, unlock=True)
    assert calls == [("seek", 0), (42, 2, 1), ("seek", 0), (42, 0, 1)]


@pytest.mark.parametrize("error", [errno.EACCES, errno.EAGAIN, errno.EDEADLK, errno.EIO])
def test_reverse_windows_lock_errors_fail_closed(monkeypatch, error):
    def unavailable(*args):
        raise OSError(error, "private OS error")

    monkeypatch.setitem(sys.modules, "msvcrt",
                        SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=unavailable))
    monkeypatch.setattr(sys, "platform", "win32")
    lock = SimpleNamespace(seek=lambda offset: None, fileno=lambda: 42)
    expected = OSError if error == errno.EIO else BlockingIOError
    with pytest.raises(expected) as caught:
        RECONCILE._reverse_fence_lock(lock)
    assert caught.value.errno == error
    if error == errno.EIO:
        assert not isinstance(caught.value, BlockingIOError)


def test_reverse_pg_write(parity_stores, tmp_path, capsys):
    source, database = parity_stores
    parent = source.parent["session_id"]
    event = {"session_id": parent, "seq": 3, "turn_id": None, "type": "message",
             "data_json": '{"precise":0.10000000000000001,"value":null}',
             "created_at": float.fromhex("0x1.a24c65e000003p+30")}
    _parity_seed(database, "app_session_events", event)
    database.change("UPDATE app_sessions SET last_seq = %s WHERE session_id = %s", (3, parent))
    approval = _reverse_snapshot(source)["app_approvals"][0]
    approval.update(confirmation_id=_unique("pg-only"), consumed=True, approved=None,
                    decided_by=None, params_json="null")
    _parity_seed(database, "app_approvals", approval)
    # The same transaction also repairs a consumed flag on an existing approval.
    source.source.raw("UPDATE approvals SET consumed = 0")
    before = _reverse_snapshot(source)
    plan, planned = _reverse_plan(source, tmp_path)
    assert _reverse_snapshot(source) == before
    assert planned["tables"]["app_session_events"]["inserts"] == 1
    assert planned["tables"]["app_approvals"]["inserts"] == 1
    assert planned["tables"]["app_approvals"]["updates"] == 1
    guards = _reverse_guards(source, plan, tmp_path)
    receipt = _reverse_apply(source, plan, guards)
    assert receipt["success"] and receipt["applied"]
    after = _reverse_snapshot(source)
    assert after["app_sessions"][0]["last_seq"] == 3
    event_spec = RECONCILE._parity_tables()["app_session_events"]
    assert RECONCILE._parity_encode_row(event_spec, after["app_session_events"][-1]) == RECONCILE._parity_encode_row(event_spec, event)
    restored = next(r for r in after["app_approvals"] if r["confirmation_id"] == approval["confirmation_id"])
    assert restored == approval
    assert all(r["consumed"] == 1 for r in after["app_approvals"])
    assert _parity_cli(source, tmp_path, capsys)[0] == 0


def test_reverse_delete(parity_stores, tmp_path):
    source, database = parity_stores
    extra = source.source.session()
    source.source.event(extra["session_id"])
    source.source.approval(extra["session_id"])
    source.checkpoint(checkpoint_id="sqlite-only")
    plan, receipt = _reverse_plan(source, tmp_path)
    document = json.loads(plan.read_text())
    deletes = [op for op in document["operations"] if op["action"] == "delete"]
    assert [op["table"] for op in deletes] == [
        "app_session_checkpoints", "app_approvals", "app_session_events", "app_sessions"]
    assert receipt["tables"]["app_sessions"]["deletes"] == 1
    _reverse_apply(source, plan, _reverse_guards(source, plan, tmp_path))
    assert RECONCILE.reconcile_parity(sqlite_path=source.path)["exact_equal"]


def test_reverse_annex_preserves_nulls_and_all_columns(parity_stores, tmp_path):
    source, database = parity_stores
    database.change("UPDATE app_session_checkpoints SET label = NULL, drawing_version = %s", ("001.00",))
    database.change("UPDATE app_session_policies SET policy = %s, updated_at = NULL", ("confirm_all",))
    checkpoint = _reverse_snapshot(source)["app_session_checkpoints"][0]
    checkpoint.update(checkpoint_id="pg-only-annex", session_id="orphan-kept", label=None)
    _parity_seed(database, "app_session_checkpoints", checkpoint)
    plan, _ = _reverse_plan(source, tmp_path)
    _reverse_apply(source, plan, _reverse_guards(source, plan, tmp_path))
    after = _reverse_snapshot(source)
    assert after["app_session_policies"][0]["updated_at"] is None
    assert next(r for r in after["app_session_checkpoints"] if r["checkpoint_id"] == "pg-only-annex") == checkpoint
    assert RECONCILE.reconcile_parity(sqlite_path=source.path)["exact_equal"]


def test_reverse_crash(parity_stores, tmp_path, monkeypatch):
    source, database = parity_stores
    database.change("UPDATE app_sessions SET title = %s", ("PG title",))
    database.change("UPDATE app_approvals SET consumed = %s", (False,))
    plan, _ = _reverse_plan(source, tmp_path)
    guards = _reverse_guards(source, plan, tmp_path)
    before, original = _reverse_snapshot(source), RECONCILE._reverse_mutate
    calls = []

    def crash(connection, operation, tables, deadline):
        original(connection, operation, tables, deadline)
        calls.append(operation["table"])
        if len(calls) == 2:
            raise RuntimeError("private-secret-payload")

    monkeypatch.setattr(RECONCILE, "_reverse_mutate", crash)
    with pytest.raises(RECONCILE.ReverseError) as error:
        _reverse_apply(source, plan, guards)
    assert "private-secret-payload" not in str(error.value)
    assert len(calls) == 2 and _reverse_snapshot(source) == before


@pytest.mark.parametrize("side", ["postgres", "sqlite"])
def test_reverse_stale_plan(parity_stores, tmp_path, side):
    source, database = parity_stores
    plan, _ = _reverse_plan(source, tmp_path)
    guards = _reverse_guards(source, plan, tmp_path)
    if side == "postgres":
        database.change("UPDATE app_sessions SET title = %s", ("after planning",))
    else:
        source.source.raw("UPDATE sessions SET title = ?", ("after planning",))
    before = _reverse_snapshot(source)
    with pytest.raises(RECONCILE.ReverseError, match="stale plan"):
        _reverse_apply(source, plan, guards)
    assert _reverse_snapshot(source) == before


@pytest.mark.parametrize("state", [None, "missing", "1", "garbage", '{"fenced_at":"now","holder":"me"}'])
def test_reverse_missing_fence(parity_stores, tmp_path, state):
    source, database = parity_stores
    database.change("UPDATE app_sessions SET title = %s", ("PG title",))
    plan, _ = _reverse_plan(source, tmp_path)
    guards = _reverse_guards(source, plan, tmp_path)
    if state is None:
        guards["fence_file"] = None
    elif state == "missing":
        guards["fence_file"].unlink()
    else:
        guards["fence_file"].write_text(state)
    before = _reverse_snapshot(source)
    with pytest.raises(RECONCILE.ReverseError):
        _reverse_apply(source, plan, guards)
    assert _reverse_snapshot(source) == before


@pytest.mark.parametrize("loss", ["opened", "replaced", "lock_replaced"])
def test_reverse_fence_lost(parity_stores, tmp_path, monkeypatch, loss):
    source, database = parity_stores
    database.change("UPDATE app_sessions SET title = %s", ("PG title",))
    plan, _ = _reverse_plan(source, tmp_path)
    guards = _reverse_guards(source, plan, tmp_path)
    before, original = _reverse_snapshot(source), RECONCILE._parity_merge
    mutated = []
    mutate = RECONCILE._reverse_mutate
    original_stat = Path.stat

    def record(*args):
        mutate(*args)
        mutated.append(True)

    def lose_fence(*args):
        result = original(*args)
        if mutated:  # During the final parity pass, immediately before COMMIT.
            fence = guards["fence_file"]
            if loss == "opened":
                fence.write_text("1")
            elif loss == "replaced":
                replacement = tmp_path / "replacement.fence"
                replacement.write_text("0")
                replacement.replace(fence)
            else:
                lock_path = Path(str(fence) + ".lock")
                if sys.platform == "win32":
                    # Windows prevents replacing an open CRT lock handle.
                    # Inject the replaced identity observed on a shared store.
                    def replaced_stat(path, *args, **kwargs):
                        stat = original_stat(path, *args, **kwargs)
                        return (SimpleNamespace(st_dev=stat.st_dev, st_ino=stat.st_ino + 1)
                                if path == lock_path else stat)

                    monkeypatch.setattr(Path, "stat", replaced_stat)
                else:
                    replacement = tmp_path / "replacement.lock"
                    replacement.write_text("")
                    replacement.replace(lock_path)
        return result

    monkeypatch.setattr(RECONCILE, "_reverse_mutate", record)
    monkeypatch.setattr(RECONCILE, "_parity_merge", lose_fence)
    with pytest.raises(RECONCILE.ReverseError, match="fence"):
        _reverse_apply(source, plan, guards)
    assert mutated and _reverse_snapshot(source) == before


def test_reverse_fence_lock_timeout(tmp_path):
    fence = tmp_path / "writers.fence"
    fence.write_text("0")
    with _hold_test_fence_lock(Path(str(fence) + ".lock")):
        with pytest.raises(RECONCILE.ReverseError, match="lock timeout"):
            with RECONCILE._reverse_fence(fence, 0):
                pytest.fail("admitted an apply while another controller held the fence lock")


def test_reverse_holds_fence_lock_through_parity(parity_stores, tmp_path, monkeypatch):
    source, database = parity_stores
    database.change("UPDATE app_sessions SET title = %s", ("PG title",))
    plan, _ = _reverse_plan(source, tmp_path)
    guards = _reverse_guards(source, plan, tmp_path)
    original, checks = RECONCILE._parity_merge, []

    def check_lock(*args):
        with pytest.raises(OSError) as busy:
            with _hold_test_fence_lock(Path(str(guards["fence_file"]) + ".lock")):
                pytest.fail("writer fence lock released before parity")
        assert busy.value.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
        checks.append(True)
        return original(*args)

    monkeypatch.setattr(RECONCILE, "_parity_merge", check_lock)
    assert _reverse_apply(source, plan, guards)["success"]
    assert len(checks) == 10  # Five tables before mutation, five before commit.
    with _hold_test_fence_lock(Path(str(guards["fence_file"]) + ".lock")):
        pass


def test_reverse_atomic_plan_failure_keeps_reviewed_file(tmp_path):
    plan = tmp_path / "reviewed.json"
    plan.write_text("previous reviewed plan")

    def failure():
        yield {"table": "app_sessions", "action": "delete", "key": {"session_id": "s"}}
        raise RuntimeError("injected read failure")

    with pytest.raises(RuntimeError, match="injected read failure"):
        RECONCILE._reverse_write_plan(plan, {"schema": "leaf.sessions-reverse.v1"},
                                      failure(), float("inf"))
    assert plan.read_text() == "previous reviewed plan"
    assert not list(tmp_path.glob(".sessions-reverse-*"))


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("with_operations", [False, True], ids=["empty", "operations"])
def test_reverse_plan_line_endings(tmp_path, newline, with_operations):
    plan = tmp_path / "plan.json"
    metadata = {"schema": "leaf.sessions-reverse.v1"}
    operations = [
        {"table": "app_sessions", "action": "insert",
         "row": {"session_id": "s", "title": "line\r\nbreak \u2603"}},
        {"table": "app_session_events", "action": "insert",
         "row": {"session_id": "s", "seq": 7}},
    ] if with_operations else []
    digest = RECONCILE._reverse_write_plan(plan, metadata, iter(operations), float("inf"))
    original = plan.read_bytes()
    assert b"\r" not in original and original.endswith(b"\n")
    plan.write_bytes(original.replace(b"\n", newline))
    observed = []
    assert RECONCILE._reverse_read_plan(plan, float("inf"), observed.append) == (metadata, digest)
    assert observed == operations


@pytest.mark.parametrize("content", [None, b"\xff\n"], ids=["missing", "non-ascii"])
def test_reverse_unreadable_plan_is_unavailable(tmp_path, content):
    plan = tmp_path / "plan.json"
    if content is not None:
        plan.write_bytes(content)
    with pytest.raises(RECONCILE.ReverseError,
                       match="store, plan or guard unavailable; transaction rolled back"):
        RECONCILE.reconcile_reverse(sqlite_path=tmp_path / "absent.db",
                                    plan_path=plan, apply=True)
    assert not (tmp_path / "absent.db").exists()


def test_reverse_crlf_plan_apply(parity_stores, tmp_path):
    source, database = parity_stores
    database.change("UPDATE app_sessions SET title = %s", ("PG title",))
    plan, receipt = _reverse_plan(source, tmp_path)
    guards = _reverse_guards(source, plan, tmp_path)
    original = plan.read_bytes()
    assert b"\r" not in original
    plan.write_bytes(original.replace(b"\n", b"\r\n"))
    applied = _reverse_apply(source, plan, guards)
    assert applied["success"] and applied["plan_hash"] == receipt["plan_hash"]
    assert RECONCILE.reconcile_parity(sqlite_path=source.path)["exact_equal"]


def test_reverse_rerun_noop(parity_stores, tmp_path, monkeypatch):
    source, database = parity_stores
    database.change("UPDATE app_sessions SET title = %s", ("PG title",))
    plan, _ = _reverse_plan(source, tmp_path)
    guards = _reverse_guards(source, plan, tmp_path)
    _reverse_apply(source, plan, guards)
    # A new reviewed plan binds the now-equal stores. Reusing a plan whose
    # target was changed by apply is intentionally stale, like any other edit.
    plan, receipt = _reverse_plan(source, tmp_path)
    assert receipt["changes"] == 0 and json.loads(plan.read_text())["operations"] == []
    before = source.path.read_bytes()

    def unexpected(*args):
        pytest.fail("equal rerun issued a mutation")

    monkeypatch.setattr(RECONCILE, "_reverse_mutate", unexpected)
    assert _reverse_apply(source, plan, guards)["changes"] == 0
    assert source.path.read_bytes() == before
    assert _reverse_apply(source, plan, guards)["changes"] == 0


def test_reverse_bad_plan_hash(parity_stores, tmp_path):
    source, database = parity_stores
    database.change("UPDATE app_sessions SET title = %s", ("PG title",))
    plan, _ = _reverse_plan(source, tmp_path)
    guards = _reverse_guards(source, plan, tmp_path)
    original = plan.read_bytes().decode("ascii")
    digest = json.loads(original)["plan_hash"]
    plan.write_bytes(original.replace(digest, "0" * 64).encode("ascii"))
    before = _reverse_snapshot(source)
    with pytest.raises(RECONCILE.ReverseError, match="plan_hash"):
        _reverse_apply(source, plan, guards)
    assert _reverse_snapshot(source) == before


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_reverse_plan_ordering_and_hash_checks(parity_stores, tmp_path, newline):
    source, database = parity_stores
    source.source.raw("DELETE FROM session_events")
    source.source.raw("DELETE FROM sessions")
    plan, first = _reverse_plan(source, tmp_path)
    original = plan.read_bytes()
    _, second = _reverse_plan(source, tmp_path)
    assert first["plan_hash"] == second["plan_hash"] and plan.read_bytes() == original
    inserts = [op for op in json.loads(original)["operations"] if op["action"] == "insert"]
    assert [op["table"] for op in inserts] == ["app_sessions", "app_session_events", "app_session_events"]
    guards = _reverse_guards(source, plan, tmp_path)
    # Even a self-consistently rehashed operation cannot authorize an action
    # that the newly observed stores do not reproduce.
    changed = original.decode("ascii").replace('"action":"insert"', '"action":"delete"', 1)
    document = json.loads(changed)
    digest = RECONCILE._reverse_hasher(document["metadata"])
    for operation in document["operations"]:
        RECONCILE._reverse_hash_operation(digest, operation)
    plan.write_bytes(changed.replace(document["plan_hash"], digest.hexdigest()).encode("ascii")
                     .replace(b"\n", newline))
    assert RECONCILE._reverse_read_plan(plan, float("inf"))[1] == digest.hexdigest()
    before = _reverse_snapshot(source)
    with pytest.raises(RECONCILE.ReverseError, match="stale plan"):
        _reverse_apply(source, plan, guards)
    assert _reverse_snapshot(source) == before


def test_reverse_fk_safe_sql_order():
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("CREATE TABLE sessions (session_id TEXT PRIMARY KEY, title TEXT)")
        connection.execute("CREATE TABLE session_events (session_id TEXT REFERENCES sessions(session_id),"
                           " seq INTEGER, type TEXT, PRIMARY KEY(session_id, seq))")
        tables = {
            "app_sessions": {"source": "sessions", "keys": ("session_id",),
                             "columns": {"session_id": "text", "title": "text"}},
            "app_session_events": {"source": "session_events", "keys": ("session_id", "seq"),
                                   "columns": {"session_id": "text", "seq": "int", "type": "text"}},
        }
        operations = [
            {"table": "app_sessions", "action": "insert", "row": {"session_id": "s", "title": None}},
            {"table": "app_session_events", "action": "insert", "row": {"session_id": "s", "seq": 7, "type": "event"}},
            {"table": "app_session_events", "action": "delete", "key": {"session_id": "s", "seq": 7}},
            {"table": "app_sessions", "action": "delete", "key": {"session_id": "s"}},
        ]
        for operation in operations:
            RECONCILE._reverse_mutate(connection, operation, tables, float("inf"))
        assert list(connection.execute("PRAGMA foreign_key_check")) == []
        assert connection.total_changes == 4
    finally:
        connection.close()


@pytest.mark.parametrize("defect", ["missing", "hash", "identity", "unmatched"])
def test_reverse_baseline_required_and_bound(parity_stores, tmp_path, defect):
    source, database = parity_stores
    plan, _ = _reverse_plan(source, tmp_path)
    guards = _reverse_guards(source, plan, tmp_path)
    baseline_path = guards["baseline_path"]
    receipt = json.loads(baseline_path.read_text())
    if defect == "missing":
        guards["baseline_path"] = None
    else:
        if defect == "hash":
            receipt["identity_hash"] = "0" * 64
        elif defect == "unmatched":
            receipt["matched"] = False
        else:
            receipt["observations"]["storage"]["value"]["path"] += ".other"
            values = {k: v["value"] for k, v in receipt["observations"].items()}
            receipt["identity_hash"] = hashlib.sha256(RECONCILE._reverse_json(values).encode()).hexdigest()
        baseline_path.write_text(json.dumps(receipt))
    before = _reverse_snapshot(source)
    with pytest.raises(RECONCILE.ReverseError, match="baseline"):
        _reverse_apply(source, plan, guards)
    assert _reverse_snapshot(source) == before


def test_reverse_parity_failure_rolls_back(parity_stores, tmp_path, monkeypatch):
    source, database = parity_stores
    database.change("UPDATE app_sessions SET title = %s", ("PG title",))
    plan, _ = _reverse_plan(source, tmp_path)
    guards = _reverse_guards(source, plan, tmp_path)
    before = _reverse_snapshot(source)
    monkeypatch.setattr(RECONCILE, "_reverse_mutate", lambda *args: None)
    with pytest.raises(RECONCILE.ReverseError, match="exact parity"):
        _reverse_apply(source, plan, guards)
    assert _reverse_snapshot(source) == before


def test_reverse_deadline_rolls_back(parity_stores, tmp_path, monkeypatch):
    source, database = parity_stores
    database.change("UPDATE app_sessions SET title = %s", ("PG title",))
    plan, _ = _reverse_plan(source, tmp_path)
    guards = _reverse_guards(source, plan, tmp_path)
    before, original = _reverse_snapshot(source), RECONCILE._reverse_mutate

    def expire(*args):
        original(*args)
        monkeypatch.setattr(RECONCILE.time, "monotonic", lambda: args[-1] + 1)

    monkeypatch.setattr(RECONCILE, "_reverse_mutate", expire)
    with pytest.raises(RECONCILE.ReverseError):
        _reverse_apply(source, plan, guards)
    assert _reverse_snapshot(source) == before


@pytest.mark.parametrize("side", ["postgres", "sqlite"])
def test_reverse_oversized_row_refused(parity_stores, tmp_path, monkeypatch, side):
    source, database = parity_stores
    if side == "postgres":
        database.change("UPDATE app_session_checkpoints SET label = %s", ("x" * 1000,))
    else:
        source.source.raw("UPDATE session_checkpoints SET label = ?", ("x" * 1000,))
    monkeypatch.setattr(RECONCILE, "_PARITY_MAX_BYTES", 2 * 1024 * 1024 + 256 * 1024)
    plan = tmp_path / "reverse-plan.json"
    plan.write_text("old reviewed plan")
    before = _reverse_snapshot(source)
    with pytest.raises(RECONCILE.ReverseError):
        RECONCILE.reconcile_reverse(sqlite_path=source.path, plan_path=plan)
    assert plan.read_text() == "old reviewed plan" and _reverse_snapshot(source) == before
    assert not list(tmp_path.glob(".sessions-reverse-*"))


@pytest.mark.parametrize("card", [None, {}, {"card_id": "x"}, {"card_id": "x", "signature": ""}])
def test_reverse_production_card_guard(tmp_path, card):
    path = tmp_path / "card.json"
    if card is not None:
        path.write_text(json.dumps(card))
    with pytest.raises(RECONCILE.ReverseError, match="signed-card"):
        RECONCILE.reconcile_reverse(sqlite_path=tmp_path / "absent.db",
            plan_path=tmp_path / "plan.json", production=True,
            signed_card=path if card is not None else None)
    assert not (tmp_path / "absent.db").exists()


def test_reverse_production_uses_same_apply_path(parity_stores, tmp_path):
    source, database = parity_stores
    database.change("UPDATE app_sessions SET title = %s", ("production path",))
    plan, _ = _reverse_plan(source, tmp_path)
    guards = _reverse_guards(source, plan, tmp_path)
    card = tmp_path / "card.json"
    card.write_text(json.dumps({"card_id": "release-1202", "signature": "format-only"}))
    assert _reverse_apply(source, plan, guards, production=True, signed_card=card)["success"]
    assert RECONCILE.reconcile_parity(sqlite_path=source.path)["exact_equal"]


def test_reverse_cli_redacts_and_protects_inputs(parity_stores, tmp_path, capsys):
    source, database = parity_stores
    database.change("UPDATE app_sessions SET title = %s", ("secret-title",))
    argv = ["--mode", "reverse", "--scope", "all", "--sqlite", str(source.path)]
    before = source.path.read_bytes()
    assert RECONCILE.main([*argv, "--plan", str(source.path)]) == 2
    assert "must not overwrite" in capsys.readouterr().err
    assert source.path.read_bytes() == before
    plan = tmp_path / "plan.json"
    assert RECONCILE.main([*argv, "--plan", str(plan)]) == 0
    output = capsys.readouterr()
    assert "secret-title" not in output.out + output.err
    guards = _reverse_guards(source, plan, tmp_path)
    assert RECONCILE.main([*argv, "--plan", str(plan), "--apply",
        "--baseline", str(guards["baseline_path"]), "--fence-file", str(guards["fence_file"])]) == 0
    assert "secret-title" not in capsys.readouterr().out
