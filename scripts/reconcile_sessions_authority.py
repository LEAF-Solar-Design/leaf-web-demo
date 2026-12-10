#!/usr/bin/env python3
"""Incorporate legacy SQLite session rows into the PostgreSQL authority.

Mirrors ``scripts/reconcile_customization_authority.py`` for the three session
table pairs (``sessions``/``app_sessions``, ``session_events``/
``app_session_events``, ``approvals``/``app_approvals``). It exists so a
``LEAF_SESSIONS_STORE`` promotion out of ``dual_write_shadow`` has a gate: a
backfill that fills the history predating dual-write, and a full-data parity
check that proves the two stores agree.

Semantics, all three load-bearing:

* **Target-only rows are expected, never a failure.** Staging dual-writes while
  this runs, so PostgreSQL legitimately holds rows that SQLite does not.
* **Source-only rows are the backfill's job.** They are what ``--mode backfill``
  inserts.
* **A row present in both but disagreeing is reported, never clobbered.**
  PostgreSQL may hold the newer value, so backfill never updates or deletes.

Exit codes:

* ``0`` reconciled: every legacy row has a matching target row.
* ``1`` ran to completion but parity failed. The per-table breakdown is on
  stdout.
* ``2`` could not run (bad schema, missing migration, locked source, ...). The
  reason is on stderr.

The command prints counts, reason tallies, hashed primary keys, and aggregate
digests only. It never prints tenant identifiers, event payloads, approval
params, approval payloads, or the database URL.

``--mode backfill --scope annex`` uses a separate bounded, read-only-source
path. It defaults to dry run; ``--apply`` inserts only after complete source
validation and conflict comparison. Its receipt defaults to
``annex-backfill-receipt.json`` (override with ``--receipt``; ``--receipt -``
prints it to stdout only, for a read-only container). Every apply re-reads the
SQLite source through a fresh read-only handle before COMMIT and rolls back if
its digest or file identity moved (the maintained source fence).

``--production`` is implemented for the annex backfill only, and only as an
apply: ``--mode backfill --scope annex --apply --production --approval ID``.
Before either store opens it refuses unless ``SESSIONS_DB`` is set and names
the source being read, ``LEAF_SESSIONS_STORE`` is ``dual_write`` or
``dual_write_shadow`` (sessions are mirrored, so the annex parents are in
PostgreSQL) and ``LEAF_SESSION_ANNEX_STORE`` is ``legacy`` (SQLite is still the
annex authority, so nothing serving writes the target tables and an insert can
never resurrect or shadow a live PostgreSQL row). The run is insert-only,
idempotent (a re-run inserts nothing), aborts with zero writes on any
conflicting or invalid row, locks both target tables against every writer, and
records the approval id and the observed selectors in its receipt. The approval
is an attestation from the one-shot rail that launched the task; this command
cannot verify it cryptographically, so the mechanical checks above are the
fence. Annex writes that land after the run and before the
``postgres`` flip are caught by ``--mode parity --scope all --require-exact``,
which is the cutover gate.

``--mode backfill --scope sessions`` is a dry run unless ``--apply`` is passed,
like the annex scope: without it PostgreSQL is opened read-only and nothing is
inserted. The SQLite source is never written unless a legacy table is missing
entirely and ``--apply`` asks for the app's schema bootstrap.

``--mode parity --scope all --require-exact`` is a separate, read-only gate
over all five table pairs. Unlike the historical coverage check, it rejects
target-only rows. JSON is read as text on both sides, decoded once with exact
Decimal numbers, then encoded with recursively tagged types and sorted object
keys (last duplicate key wins, as in JSONB). Text is unchanged UTF-8; SQL NULL
is distinct from JSON null. Receipts contain hashed keys and column names only.

``--mode reverse --scope all --plan PATH`` writes a private, deterministic
plan containing row data. Add ``--apply --baseline RECEIPT --fence-file PATH``
to execute that exact plan in one SQLite transaction. The operator must stop
ALL session and annex writers, then close the shared drawing-style fence with
``0`` (``1`` means open). Its matching ``.lock`` is held exclusively through
commit. This operational assertion does not stop session writers by itself.
Production additionally checks a JSON card with nonempty ``card_id`` and
``signature`` strings; cryptographic verification belongs to the release step.
Plans are written as ASCII bytes with LF records; CRLF records are also accepted
with the same canonical hash on every platform.
"""
from __future__ import annotations

import argparse
import errno
import functools
import hashlib
import importlib.util
import json
import math
import os
import queue
import re
import sqlite3
import struct
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterator, Mapping, Sequence


ROOT = Path(__file__).resolve().parents[1]


def _platform_db() -> Any:
    package_dir = ROOT / "platform"
    if "leaf_platform" not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            "leaf_platform",
            package_dir / "__init__.py",
            submodule_search_locations=[str(package_dir)],
        )
        if spec is None or spec.loader is None:
            raise RuntimeError("could not load the platform package")
        module = importlib.util.module_from_spec(spec)
        sys.modules["leaf_platform"] = module
        spec.loader.exec_module(module)
    import leaf_platform.db as database

    return database


def _session_store() -> Any:
    """Import the app's own legacy session store.

    Reused rather than reimplemented for two reasons: ``_json_value`` is the
    exact JSON coercion the dual-write path applies, and ``_db()`` is the only
    place the legacy schema is created and additively migrated.
    """
    server_dir = str(ROOT / "server")
    if server_dir not in sys.path:
        sys.path.insert(0, server_dir)
    import session_store

    return session_store


TEXT = "text"
FLOAT = "float"
INT = "int"
BOOL = "bool"
JSON = "json"

# Keyed by TARGET table, in FOREIGN KEY ORDER. ``app_session_events.session_id``
# REFERENCES ``app_sessions(session_id) ON DELETE CASCADE``, so sessions must be
# inserted first or every event insert fails. ``_insert_snapshot`` iterates this
# mapping directly and ``test_backfill_inserts_sessions_before_events`` pins the
# order, so do not reorder these entries.
TABLE_COLUMNS: dict[str, dict[str, str]] = {
    "app_sessions": {
        "session_id": TEXT,
        "tenant_id": TEXT,
        "drawing_id": TEXT,
        "status": TEXT,
        "created_at": FLOAT,
        "updated_at": FLOAT,
        "last_seq": INT,
        "active_turn_id": TEXT,
        "turn_started_at": FLOAT,
        "active_turn_tier": TEXT,
        "active_turn_subject": TEXT,
        "model": TEXT,
        # 0053 (review finding 8): the conversation scope envelope, the
        # listed title, and the incrementally-maintained turn count. Omitting
        # a column here means backfill silently writes rows without it (and,
        # since the title write is `title IS NULL` guarded, a backfilled
        # session would re-title itself from a later prompt) and parity mode
        # cannot see it diverge -- the exact defect this entry closes.
        "scope_kind": TEXT,
        "scope_handle": TEXT,
        "title": TEXT,
        "turn_count": INT,
    },
    "app_session_events": {
        "session_id": TEXT,
        "seq": INT,
        "turn_id": TEXT,
        "type": TEXT,
        "data_json": JSON,
        "created_at": FLOAT,
    },
    "app_approvals": {
        "confirmation_id": TEXT,
        "session_id": TEXT,
        "tenant_id": TEXT,
        "turn_id": TEXT,
        "tool": TEXT,
        "params_json": JSON,
        "capability": TEXT,
        "rationale": TEXT,
        "kind": TEXT,
        "payload_json": JSON,
        "decided": BOOL,
        "approved": BOOL,
        "decided_by": TEXT,
        "created_at": FLOAT,
        "expires_at": FLOAT,
        "consumed": BOOL,
    },
}

LEGACY_TABLES: dict[str, str] = {
    "app_sessions": "sessions",
    "app_session_events": "session_events",
    "app_approvals": "approvals",
}

_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    "app_sessions": ("session_id",),
    "app_session_events": ("session_id", "seq"),
    "app_approvals": ("confirmation_id",),
}

# Columns that arrive after 0012_sessions.sql. A target database behind these
# migrations lacks the column, and a bare INSERT would surface a driver error
# naming an undefined column rather than the migration to apply.
_MIGRATION_COLUMNS: dict[tuple[str, str], str] = {
    ("app_sessions", "model"): "0019_sessions_model.sql",
    ("app_sessions", "active_turn_subject"): "0022_sessions_active_turn_subject.sql",
    ("app_sessions", "scope_kind"): "0053_session_scope.sql",
    ("app_sessions", "scope_handle"): "0053_session_scope.sql",
    ("app_sessions", "title"): "0053_session_scope.sql",
    ("app_sessions", "turn_count"): "0053_session_scope.sql",
}

# NOT NULL on the PostgreSQL side only. Legacy SQLite declares none of these
# (``created_at REAL`` with no constraint, ``decided INTEGER DEFAULT 0``), so a
# legacy NULL is unbackfillable and must be reported rather than coerced to a
# value the app never wrote.
_TARGET_NOT_NULL: dict[str, tuple[str, ...]] = {
    "app_sessions": (
        "session_id", "tenant_id", "drawing_id", "status",
        "created_at", "updated_at", "last_seq",
    ),
    "app_session_events": ("session_id", "seq", "type", "data_json", "created_at"),
    "app_approvals": ("confirmation_id", "decided", "created_at", "consumed"),
}

_WRITE_FENCE = 0x4C454146534553

_ENSURE_ATTEMPTS = 6
_ENSURE_BACKOFF_SECONDS = 2.0

# How many primary keys to report per table per defect class. Enough to act on,
# bounded so a badly drifted store cannot produce an unbounded receipt.
_KEY_SAMPLE_LIMIT = 20


def authority_digest(snapshot: Mapping[str, Sequence[Mapping[str, Any]]]) -> str:
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def authority_counts(
    snapshot: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, int]:
    return {table: len(snapshot.get(table, ())) for table in TABLE_COLUMNS}


def _is_locked_error(error: sqlite3.OperationalError) -> bool:
    message = str(error).lower()
    return "locked" in message or "busy" in message


def _reject_json_constant(name: str) -> Any:
    """JSON has no NaN or Infinity, and jsonb rejects them.

    Python's ``json.loads`` accepts them anyway, which would let text through
    here that then fails at INSERT. Refuse it so it is reported as invalid.
    """
    raise ValueError(f"{name} is not valid JSON")


def _json_scalars(text: str) -> Any:
    """Parse JSON without losing numeric precision.

    ``json.loads`` decodes every JSON number to a binary float, so the JSONB
    values ``0.1`` and ``0.10000000000000001`` both become Python ``0.1`` and
    compare equal. PostgreSQL stores JSONB numbers as arbitrary-precision
    ``numeric`` and keeps them distinct, so that collapse lets ``reconcile()``
    exit 0 while the stores genuinely differ.

    ``parse_int`` matters as much as ``parse_float``, and for the opposite
    reason. ``parse_float`` alone leaves JSON integers as Python ``int``, so
    ``100`` and ``1e2`` -- the SAME jsonb number, written differently by the two
    stores -- would encode as ``100`` and ``"1E+2"`` and be reported as a
    conflict that does not exist. A gate that cries wolf gets overridden, so
    every number goes to ``Decimal`` and through one canonical form.
    """
    return json.loads(
        text,
        parse_float=Decimal,
        parse_int=Decimal,
        parse_constant=_reject_json_constant,
    )


def _encode_exact(value: Decimal) -> str:
    """Canonical string for one Decimal, built WITHOUT rounding.

    The obvious spelling, ``str(value.normalize())``, is wrong here.
    ``normalize()`` rounds to the active decimal context first, and the default
    context precision is 28 significant digits, so
    ``1.00000000000000000000000000001`` and
    ``1.00000000000000000000000000002`` -- two valid, unequal jsonb numbers --
    both come back as ``1``. PostgreSQL ``numeric`` holds far more than 28
    digits, so that is a false pass in the one direction this gate exists to
    prevent.

    Building the form from ``as_tuple()`` touches no context: strip trailing
    zero digits by hand (so ``0.10``, ``100.0`` and ``1e2`` still fold onto
    their equivalents) and fold every zero, signed or not, onto ``"0"``.
    """
    if not isinstance(value, Decimal):
        raise TypeError(f"cannot encode {type(value).__name__} for comparison")
    sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        # NaN / Infinity. _reject_json_constant keeps these out of a parsed
        # document, so reaching here means a caller built one directly.
        raise ValueError("cannot encode a non-finite number for comparison")
    kept = list(digits)
    while len(kept) > 1 and kept[-1] == 0:
        kept.pop()
        exponent += 1
    if kept == [0]:
        return "0"
    mantissa = "".join(str(digit) for digit in kept)
    return f"{'-' if sign else ''}{mantissa}E{exponent}"


def _canonical_json(value: Any) -> Any:
    """Tag EVERY JSON type, recursively, so no tag can collide with the data.

    Tagging only numbers was not enough. A marker like ``["num", "1E0"]`` is
    itself an ordinary JSON array, so a document that literally CONTAINS the
    array ``["num", "1E0"]`` encoded identically to the number ``1`` and the two
    certified equal. Swapping the marker for a different array, object or string
    just moves the collision.

    The fix is that nothing reaches the encoder untagged: every node becomes a
    two-element array whose first element is a type tag, so a real array is
    ``["arr", [...]]`` and can never be mistaken for a tag. Object keys are
    sorted, because JSONB does not preserve insertion order.
    """
    if value is None:
        return ["null"]
    # bool BEFORE any numeric check: bool is a subclass of int.
    if isinstance(value, bool):
        return ["bool", value]
    if isinstance(value, Decimal):
        return ["num", _encode_exact(value)]
    if isinstance(value, str):
        return ["str", value]
    if isinstance(value, list):
        return ["arr", [_canonical_json(item) for item in value]]
    if isinstance(value, dict):
        return ["obj", [[key, _canonical_json(value[key])] for key in sorted(value)]]
    raise TypeError(f"cannot encode {type(value).__name__} for comparison")


def _normalize(kind: str, value: Any) -> Any:
    """Coerce one column to the single form both stores can be compared in.

    Float columns (``created_at``, ``updated_at``, ``turn_started_at``,
    ``expires_at``) are compared EXACTLY, with no tolerance. SQLite ``REAL`` and
    PostgreSQL ``DOUBLE PRECISION`` are both IEEE-754 binary64 and both drivers
    hand back a Python ``float``, so a value written by the dual-write path
    round-trips bit-for-bit; a tolerance would only let a genuinely different
    timestamp pass as equal. This deliberately matches ``session_store``'s
    ``_shadow_equal``, which compares whole dicts with a bare ``!=``. The two
    definitions of "equal" must not disagree, or a shadow read would fail on a
    pair this command has already certified.

    The result feeds INSERT. It is NOT sufficient for comparison on its own --
    see ``_comparable_value``.
    """
    if value is None:
        return None
    if kind == JSON:
        # Deliberately returns the RAW TEXT, unparsed. Both stores hand JSON in
        # as text (SQLite natively, PostgreSQL via ::text), and the insert path
        # writes that text straight back to ``%s::jsonb``. Round-tripping
        # through Python would rewrite the value -- notably it would rewrite
        # every JSON number through a binary float, so a backfill could silently
        # store 0.1 where the source held 0.10000000000000001.
        #
        # It also keeps the JSON literal `null` (the text "null", which
        # satisfies data_json's NOT NULL) distinct from SQL NULL (None), with no
        # sentinel needed.
        return value
    if kind == FLOAT:
        return float(value)
    if kind == INT:
        return int(value)
    if kind == BOOL:
        # INTEGER 0/1 in SQLite, BOOLEAN in PostgreSQL.
        return bool(value)
    return value


def _normalize_row(table: str, row: Mapping[str, Any]) -> dict[str, Any]:
    columns = TABLE_COLUMNS[table]
    return {column: _normalize(kind, row[column]) for column, kind in columns.items()}


def _comparable_value(kind: str, value: Any) -> Any:
    """Tag a column so equality cannot erase a distinguishable database state.

    ``_normalize`` produces values to INSERT, and plain Python equality over
    those is too weak to compare with: ``1 == True`` and ``0 == False``, so a
    source ``data_json`` of ``{"flag": 1}`` would certify equal to a target
    ``{"flag": true}``; and SQL NULL and the JSON literal ``null`` are different
    states in the same column. Tagging the kind and distinguishing SQL NULL from
    JSON null makes the comparison exact. The customization template compares
    canonical JSON strings for the same reason.

    Callers must compare the ENCODED form (``_comparable_row``), not these
    structures: the parsed JSON payload still contains Python values, where
    ``1 == True`` holds.
    """
    if kind == JSON:
        if value is None:
            return ["sql_null"]
        # Both sides arrive as text here (SQLite natively, PostgreSQL via
        # ::text), so this parses once and compares like with like. Parsed
        # losslessly: see _json_scalars.
        try:
            return ["json", _canonical_json(_json_scalars(value))]
        except ValueError:
            # Not valid JSON at all. Tag it verbatim so it can never compare
            # equal to a parsed value, and let _invalid_json_defects report it.
            #
            # ValueError ONLY. _canonical_json raises TypeError when it meets a
            # type it does not tag, which means a bug in this file rather than
            # bad data; swallowing that here would report the defect as
            # "invalid_json" on both sides and quietly hide it.
            return ["invalid_json", repr(value)]
    if value is None:
        return None
    if kind == FLOAT:
        # NEVER float(value) on an arbitrary value. SQLite is dynamically typed,
        # so a REAL column can hold the TEXT "1_0", and Python's float() accepts
        # digit separators and returns 10.0 -- identical to a target DOUBLE
        # PRECISION 10.0, while the legacy runtime still reads a string there
        # and _shadow_equal would reject the pair. Same erasure as the INT and
        # BOOL branches below. repr round-trips a binary64 float exactly.
        if isinstance(value, bool):
            return ["raw", repr(value)]
        if isinstance(value, (int, float)):
            return ["f", repr(float(value))]
        return ["raw", repr(value)]
    if kind == INT:
        # NEVER int(value) here. int(3.5) is 3, so a SQLite REAL 3.5 would
        # certify equal to a target BIGINT 3 -- and unlike the source-only
        # defect codes, this path also covers rows present in BOTH stores,
        # where nothing else would catch it. An unrepresentable value is
        # tagged verbatim so it cannot collide with any clean integer.
        if isinstance(value, int) and not isinstance(value, bool):
            return ["i", value]
        return ["raw", repr(value)]
    if kind == BOOL:
        # Same reasoning: bool(2) is True, which would certify equal to a
        # target TRUE forever.
        if isinstance(value, bool):
            return ["b", value]
        if isinstance(value, int) and value in (0, 1):
            return ["b", bool(value)]
        return ["raw", repr(value)]
    return ["t", value]


def _comparable_row(table: str, row: Mapping[str, Any]) -> str:
    columns = TABLE_COLUMNS[table]
    tagged = {
        column: _comparable_value(kind, row[column])
        for column, kind in columns.items()
    }
    # No `default=` hook: _canonical_json has already reduced every JSON value
    # to plain, fully tagged types, so nothing exotic can reach the encoder.
    return json.dumps(tagged, sort_keys=True, separators=(",", ":"))


@contextmanager
def _legacy_connection(path: Path) -> Iterator[sqlite3.Connection]:
    """Yield the app's own lazily bootstrapped SQLite connection at ``path``.

    ``session_store._db()`` is the only place the legacy schema is created and
    additively migrated (``_SCHEMA`` plus the ``consumed``, ``active_turn_tier``,
    ``active_turn_subject`` and ``model`` ALTERs). Re-declaring that DDL here
    would drift from the schema the app actually maintains, so borrow the
    module's own bootstrap against a redirected path and restore its module
    state afterwards.
    """
    store = _session_store()
    with store._lock:
        previous_path = store.DB_PATH
        previous_conn = store._conn
        store.DB_PATH = Path(path)
        store._conn = None
        try:
            yield store._db()
        finally:
            opened = store._conn
            if opened is not None and opened is not previous_conn:
                try:
                    opened.close()
                except sqlite3.Error:
                    pass
            store.DB_PATH = previous_path
            store._conn = previous_conn


def _ensure_source_schema(
    path: Path,
    *,
    attempts: int = _ENSURE_ATTEMPTS,
    backoff_seconds: float = _ENSURE_BACKOFF_SECONDS,
    sleep: Any = time.sleep,
) -> None:
    """Run the app's own idempotent schema bootstrap on the source.

    ``session_store`` creates its tables lazily, so a store that was never
    touched, or one written before ``model``/``active_turn_subject`` existed,
    legitimately lacks tables or columns.

    This runs against the SAME database the live app is serving from, so a write
    lock held by a concurrent request is expected and recoverable. SQLite's own
    five second ``busy_timeout`` is not enough on its own: a busy database would
    otherwise turn a transient condition into a failed backfill. Retry a bounded
    number of times and let every other error surface immediately.

    Called from ``--mode backfill`` only. ``--mode parity`` must not write to the
    source at all, which is what makes its read-only claim provable by digest.
    """
    last_error: sqlite3.OperationalError | None = None
    for attempt in range(1, attempts + 1):
        try:
            with _legacy_connection(path):
                return
        except sqlite3.OperationalError as error:
            if not _is_locked_error(error):
                raise
            last_error = error
            if attempt < attempts:
                sleep(backoff_seconds)
    raise RuntimeError(
        "SQLite sessions source stayed locked after "
        f"{attempts} initialization attempts: {last_error}"
    )


def _sqlite_snapshot(path: Path) -> dict[str, list[dict[str, Any]]]:
    resolved = path.resolve(strict=True)
    if resolved.is_symlink() or not resolved.is_file():
        raise RuntimeError("SQLite sessions source must be one regular file")
    connection = sqlite3.connect(
        f"file:{resolved.as_posix()}?mode=ro", uri=True, isolation_level=None
    )
    connection.row_factory = sqlite3.Row
    # ONE encompassing read transaction. The connection is autocommit
    # (isolation_level=None), so without this each table's SELECT would be its
    # own implicit transaction and a writer committing between them would yield
    # a source snapshot that never existed as a single state -- the digest would
    # then certify a mixture. That matters precisely because this runs against
    # the database the live app is serving from.
    connection.execute("BEGIN DEFERRED")
    try:
        found = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        missing = sorted(set(LEGACY_TABLES.values()) - found)
        if missing:
            raise RuntimeError(
                "SQLite sessions source is incomplete: "
                + ",".join(missing)
                + " (run --mode backfill to bootstrap the source schema, or"
                " check --sqlite)"
            )
        snapshot: dict[str, list[dict[str, Any]]] = {}
        for table, columns in TABLE_COLUMNS.items():
            legacy = LEGACY_TABLES[table]
            present = {
                row[1]
                for row in connection.execute(f"PRAGMA table_info({legacy})")
            }
            # A legacy database written before an additive ALTER landed lacks
            # the column entirely. Selecting it would raise; the app treats it
            # as NULL, so read it as NULL rather than refusing the whole run.
            selected = ", ".join(
                column if column in present else f"NULL AS {column}"
                for column in columns
            )
            snapshot[table] = [
                dict(row)
                for row in connection.execute(
                    f"SELECT {selected} FROM {legacy} "
                    f"ORDER BY {','.join(_PRIMARY_KEYS[table])}"
                ).fetchall()
            ]
        return snapshot
    finally:
        # Read-only: nothing to commit, and ROLLBACK releases the read lock
        # promptly rather than waiting for close().
        try:
            connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        connection.close()


def _assert_target_columns(connection: Any) -> None:
    """Fail with the migration name when the target is behind 0019/0022."""
    rows = connection.execute(
        "SELECT table_name, column_name FROM information_schema.columns"
        " WHERE table_schema = current_schema()"
        " AND table_name = ANY(%s)",
        (list(TABLE_COLUMNS),),
    ).fetchall()
    present: dict[str, set[str]] = {table: set() for table in TABLE_COLUMNS}
    for row in rows:
        present.setdefault(row["table_name"], set()).add(row["column_name"])
    for table, columns in TABLE_COLUMNS.items():
        if not present.get(table):
            raise RuntimeError(
                f"PostgreSQL session schema is unavailable: {table} is missing;"
                " apply 0012_sessions.sql"
            )
        for column in columns:
            if column in present[table]:
                continue
            migration = _MIGRATION_COLUMNS.get((table, column))
            if migration is None:
                raise RuntimeError(
                    f"PostgreSQL {table} is missing column {column};"
                    " apply 0012_sessions.sql"
                )
            raise RuntimeError(
                f"PostgreSQL {table} is missing column {column};"
                f" apply migration {migration}"
            )


def _postgres_snapshot(connection: Any) -> dict[str, list[dict[str, Any]]]:
    """Snapshot the target, reading every JSON column as ``::text``.

    Letting psycopg decode JSONB is wrong for a comparison, in two ways that
    both certify differing rows as equal:

    * It decodes ``'null'::jsonb`` and SQL NULL to the SAME Python ``None``,
      although only the former satisfies a NOT NULL column.
    * It decodes the JSONB *string* ``'"true"'`` to the Python ``str``
      ``"true"``. Passing that back through ``_json_value`` -- which exists to
      parse SQLite's TEXT -- re-parses it into the boolean ``True``, so a JSONB
      string and a JSONB boolean become indistinguishable. The same collapse
      hits ``"null"``, numeric strings, and strings holding serialized objects.

    ``::text`` sidesteps both: it yields PostgreSQL's own canonical JSONB text,
    which is exactly the shape SQLite stores, so ONE parse on each side compares
    like with like. SQL NULL casts to SQL NULL and JSONB null casts to the text
    ``'null'``, so the two stay distinct with no separate probe. Key order and
    whitespace differences do not matter because both sides are parsed.
    """
    snapshot: dict[str, list[dict[str, Any]]] = {}
    for table, columns in TABLE_COLUMNS.items():
        selected = ",".join(
            f"{name}::text AS {name}" if kind == JSON else name
            for name, kind in columns.items()
        )
        snapshot[table] = [
            dict(row)
            for row in connection.execute(
                f"SELECT {selected} FROM {table} "
                f"ORDER BY {','.join(_PRIMARY_KEYS[table])}"
            ).fetchall()
        ]
    return snapshot


def _indexed_snapshot(
    snapshot: Mapping[str, Sequence[Mapping[str, Any]]], *, side: str
) -> dict[str, dict[tuple[Any, ...], dict[str, Any]]]:
    """Index by primary key, carrying both the insertable values and a
    type-exact comparison string. The two are separate on purpose: ``values``
    feeds INSERT, ``compare`` decides equality, and plain equality over
    ``values`` is too weak (see ``_comparable_value``)."""
    if set(snapshot) != set(TABLE_COLUMNS):
        raise RuntimeError(f"{side} sessions authority has an invalid table set")
    indexed: dict[str, dict[tuple[Any, ...], dict[str, Any]]] = {}
    for table, columns in TABLE_COLUMNS.items():
        rows: dict[tuple[Any, ...], dict[str, Any]] = {}
        for row in snapshot[table]:
            if set(row) != set(columns):
                raise RuntimeError(
                    f"{side} sessions authority has an invalid row shape in {table}"
                )
            key = tuple(row[column] for column in _PRIMARY_KEYS[table])
            if any(value is None for value in key):
                raise RuntimeError(
                    f"{side} sessions authority has an ambiguous primary key in {table}"
                )
            if key in rows:
                raise RuntimeError(
                    f"{side} sessions authority has a duplicate primary key in {table}"
                )
            rows[key] = {
                "values": _normalize_row(table, row),
                "compare": _comparable_row(table, row),
            }
        indexed[table] = rows
    return indexed


def _identity(row: Mapping[str, Any]) -> tuple[Any, Any]:
    return (row["tenant_id"], row["drawing_id"])


def _non_integral_defects(raw: Mapping[str, Any], columns: Sequence[str]) -> list[str]:
    """Flag a source value that ``int()`` would silently truncate.

    SQLite is dynamically typed, so an INTEGER column can hold 3.5 or "3".
    ``int(3.5)`` is 3, which would compare equal to a target BIGINT 3 and
    certify a genuine difference as clean. The app cannot write one, but this
    command exists to judge a store rather than to trust it.
    """
    defects = []
    for column in columns:
        value = raw[column]
        if value is None or (isinstance(value, int) and not isinstance(value, bool)):
            continue
        defects.append(f"non_integral:{column}")
    return defects


def _non_numeric_defects(raw: Mapping[str, Any], columns: Sequence[str]) -> list[str]:
    """Flag a timestamp column holding something that is not a number.

    A SQLite REAL column can hold TEXT. ``float("1_0")`` is ``10.0``, so such a
    value both compares equal to a real target float and would be silently
    normalized into one on insert. The target column is DOUBLE PRECISION and
    the app never wrote a string there, so report rather than coerce.
    """
    defects = []
    for column in columns:
        value = raw[column]
        if value is None:
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            continue
        defects.append(f"non_numeric:{column}")
    return defects


def _invalid_json_defects(raw: Mapping[str, Any], columns: Sequence[str]) -> list[str]:
    """Flag a JSON column whose source text will not cast to jsonb.

    The insert passes the text through verbatim, so an unparseable value would
    fail at INSERT time. Report it as an unbackfillable row instead.
    """
    defects = []
    for column in columns:
        value = raw[column]
        if value is None:
            continue
        try:
            _json_scalars(value)
        except (ValueError, TypeError):
            defects.append(f"invalid_json:{column}")
    return defects


def _session_defects(
    key: tuple[Any, ...],
    row: Mapping[str, Any],
    raw: Mapping[str, Any],
    *,
    duplicated_identities: set[tuple[Any, Any]],
    target_identities: Mapping[tuple[Any, Any], Any],
) -> list[str]:
    defects = [
        f"null_violation:{column}"
        for column in _TARGET_NOT_NULL["app_sessions"]
        if row[column] is None
    ]
    defects.extend(_non_integral_defects(raw, ("last_seq",)))
    defects.extend(_non_numeric_defects(
        raw, ("created_at", "updated_at", "turn_started_at")))
    last_seq = row["last_seq"]
    if last_seq is not None and last_seq < 0:
        # app_sessions.last_seq carries CHECK (last_seq >= 0); SQLite has none.
        defects.append("negative_last_seq")
    identity = _identity(row)
    if None not in identity:
        if identity in duplicated_identities:
            # UNIQUE (tenant_id, drawing_id) on both sides. A legacy database
            # carrying duplicates from before that index existed collides on
            # insert. Report, do not force.
            defects.append("duplicate_identity")
        holder = target_identities.get(identity)
        if holder is not None and holder != key[0]:
            defects.append("identity_conflict")
    return defects


def _event_defects(
    row: Mapping[str, Any], raw: Mapping[str, Any], *, available_sessions: set[Any]
) -> list[str]:
    defects = [
        f"null_violation:{column}"
        for column in _TARGET_NOT_NULL["app_session_events"]
        if row[column] is None
    ]
    defects.extend(_non_integral_defects(raw, ("seq",)))
    defects.extend(_non_numeric_defects(raw, ("created_at",)))
    defects.extend(_invalid_json_defects(raw, ("data_json",)))
    seq = row["seq"]
    if seq is not None and seq <= 0:
        # app_session_events.seq carries CHECK (seq > 0); SQLite has no such
        # constraint and sessions.last_seq defaults to 0. Detect and report;
        # never silently skip.
        defects.append("non_positive_seq")
    if row["session_id"] is not None and row["session_id"] not in available_sessions:
        # The FK is ON DELETE CASCADE and mandatory. An event whose session row
        # exists in neither store is reported as an orphan rather than dropped
        # or force-inserted.
        defects.append("orphan_event")
    return defects


def _approval_defects(row: Mapping[str, Any], raw: Mapping[str, Any]) -> list[str]:
    defects = [
        f"null_violation:{column}"
        for column in _TARGET_NOT_NULL["app_approvals"]
        if row[column] is None
    ]
    defects.extend(_invalid_json_defects(raw, ("params_json", "payload_json")))
    defects.extend(_non_numeric_defects(raw, ("created_at", "expires_at")))
    if row["consumed"] and not row["decided"]:
        # app_approvals carries CHECK (NOT consumed OR decided); SQLite does not.
        defects.append("consumed_without_decision")
    for column in ("decided", "approved", "consumed"):
        value = raw[column]
        if value is None or (isinstance(value, int) and value in (0, 1)):
            continue
        # bool() would map any nonzero to TRUE, so a legacy 2 would silently
        # certify equal to a target TRUE forever. The target column is BOOLEAN
        # and cannot represent it, so report rather than coerce.
        defects.append(f"non_boolean_flag:{column}")
    return defects


def _analyze(
    source: Mapping[str, Sequence[Mapping[str, Any]]],
    target: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, Any]:
    """Classify every source row against the target.

    Returns per table: rows only in the source (the backfill's work), rows only
    in the target (expected, never a failure), rows present in both that
    disagree (reported, never clobbered), and source-only rows that cannot be
    inserted at all, with their reason codes.
    """
    source_index = _indexed_snapshot(source, side="SQLite")
    target_index = _indexed_snapshot(target, side="PostgreSQL")

    identity_counts: dict[tuple[Any, Any], int] = {}
    for entry in source_index["app_sessions"].values():
        identity = _identity(entry["values"])
        if None in identity:
            continue
        identity_counts[identity] = identity_counts.get(identity, 0) + 1
    duplicated_identities = {
        identity for identity, count in identity_counts.items() if count > 1
    }
    target_identities = {
        _identity(entry["values"]): key[0]
        for key, entry in target_index["app_sessions"].items()
        if None not in _identity(entry["values"])
    }

    # Sessions present in BOTH stores whose rows disagree. Their identity is in
    # dispute, so nothing may be written beneath them: if the source row is
    # tenant A's and the target row with that session_id is tenant B's, then
    # inserting the source's events would file tenant A's events under tenant
    # B's session. Computed before events are classified, and removed from the
    # availability set below.
    conflicting_session_ids = {
        key[0]
        for key, target_entry in target_index["app_sessions"].items()
        if key in source_index["app_sessions"]
        and source_index["app_sessions"][key]["compare"] != target_entry["compare"]
    }

    raw_by_table = {
        table: {
            tuple(row[column] for column in _PRIMARY_KEYS[table]): row
            for row in source[table]
        }
        for table in TABLE_COLUMNS
    }

    tables: dict[str, Any] = {}
    insertable: dict[str, list[dict[str, Any]]] = {}

    # Sessions first: which sessions will exist decides which events are orphans.
    session_only = {
        key: entry
        for key, entry in source_index["app_sessions"].items()
        if key not in target_index["app_sessions"]
    }

    # last_seq must dominate the session's own event stream. seq is allocated in
    # exactly one place, append_event's last_seq+1, so a source where an event
    # outruns last_seq is already corrupt. It matters here and not only in the
    # abstract: after the flip _pg_append_event sets last_seq = last_seq + 1 and
    # inserts (session_id, that seq), so a stale last_seq collides with the
    # backfilled event's primary key on the first turn after cutover. Both
    # stores would hold the same broken state, so parity alone would never see
    # it. Computed over the source's FULL event stream, not just source-only
    # events.
    highest_source_seq: dict[Any, int] = {}
    for key, entry in source_index["app_session_events"].items():
        seq = entry["values"]["seq"]
        if seq is None:
            continue
        session_id = key[0]
        if seq > highest_source_seq.get(session_id, 0):
            highest_source_seq[session_id] = seq

    # The last_seq invariant is checked over EVERY source session, not only the
    # source-only ones. append_event allocates seq as last_seq+1 and writes both
    # in one transaction, so a consistent store always satisfies
    # last_seq == max(seq, 0). A SHARED session violating it reconciles happily
    # -- both stores hold the same broken state -- and then collides on the
    # first turn after the flip, which is exactly the case a parity gate has to
    # catch rather than bless.
    invariant_violations: dict[str, dict[tuple[Any, ...], list[str]]] = {
        table: {} for table in TABLE_COLUMNS
    }
    for key, entry in source_index["app_sessions"].items():
        last_seq = entry["values"]["last_seq"]
        if last_seq is None:
            continue
        expected = highest_source_seq.get(key[0], 0)
        if last_seq != expected:
            invariant_violations["app_sessions"][key] = ["last_seq_mismatch"]

    session_blocked: dict[tuple[Any, ...], list[str]] = {}
    for key, entry in session_only.items():
        row = entry["values"]
        defects = _session_defects(
            key, row, raw_by_table["app_sessions"][key],
            duplicated_identities=duplicated_identities,
            target_identities=target_identities,
        )
        if key in invariant_violations["app_sessions"]:
            defects.append("last_seq_mismatch")
        if defects:
            session_blocked[key] = defects
    insertable["app_sessions"] = [
        entry["values"] for key, entry in session_only.items()
        if key not in session_blocked
    ]
    # A parent this run can CORROBORATE FROM THE SOURCE: either a source session
    # being inserted, or one present in both stores and agreeing.
    #
    # Trusting bare target session ids was wrong. If SQLite holds an event for
    # session `s` but no session row for `s`, and PostgreSQL holds a target-only
    # session `s` belonging to a different tenant, the event would be filed under
    # that tenant's session on nothing more than a matching opaque id. The source
    # never claimed that parent, so this command must not invent the link.
    shared_agreeing_session_ids = {
        key[0]
        for key, entry in source_index["app_sessions"].items()
        if key in target_index["app_sessions"]
        and entry["compare"] == target_index["app_sessions"][key]["compare"]
    }
    available_session_ids = (
        {row["session_id"] for row in insertable["app_sessions"]}
        | shared_agreeing_session_ids
    )

    blocked_by_table = {"app_sessions": session_blocked}

    event_only = {
        key: entry
        for key, entry in source_index["app_session_events"].items()
        if key not in target_index["app_session_events"]
    }
    event_blocked: dict[tuple[Any, ...], list[str]] = {}
    for key, entry in event_only.items():
        defects = _event_defects(
            entry["values"], raw_by_table["app_session_events"][key],
            available_sessions=available_session_ids,
        )
        if key[0] in conflicting_session_ids:
            defects.append("conflicting_parent_session")
        if defects:
            event_blocked[key] = defects
    insertable["app_session_events"] = [
        entry["values"] for key, entry in event_only.items()
        if key not in event_blocked
    ]
    blocked_by_table["app_session_events"] = event_blocked

    approval_only = {
        key: entry
        for key, entry in source_index["app_approvals"].items()
        if key not in target_index["app_approvals"]
    }
    approval_blocked: dict[tuple[Any, ...], list[str]] = {}
    for key, entry in approval_only.items():
        defects = _approval_defects(
            entry["values"], raw_by_table["app_approvals"][key]
        )
        if defects:
            approval_blocked[key] = defects
    insertable["app_approvals"] = [
        entry["values"] for key, entry in approval_only.items()
        if key not in approval_blocked
    ]
    blocked_by_table["app_approvals"] = approval_blocked

    source_only_by_table = {
        "app_sessions": session_only,
        "app_session_events": event_only,
        "app_approvals": approval_only,
    }

    for table in TABLE_COLUMNS:
        blocked = blocked_by_table[table]
        conflicts: list[tuple[Any, ...]] = []
        for key, target_entry in target_index[table].items():
            source_entry = source_index[table].get(key)
            if source_entry is None:
                continue
            # Type-exact string comparison, NOT Python equality over the
            # normalized values: see _comparable_value.
            if source_entry["compare"] != target_entry["compare"]:
                conflicts.append(key)
        reasons: dict[str, int] = {}
        for defects in blocked.values():
            for defect in defects:
                reasons[defect] = reasons.get(defect, 0) + 1
        invariant = invariant_violations[table]
        invariant_reasons: dict[str, int] = {}
        for defects in invariant.values():
            for defect in defects:
                invariant_reasons[defect] = invariant_reasons.get(defect, 0) + 1
        tables[table] = {
            "invariant_violation_count": len(invariant),
            "invariant_reasons": dict(sorted(invariant_reasons.items())),
            "source_count": len(source_index[table]),
            "target_count": len(target_index[table]),
            "source_only_count": len(source_only_by_table[table]),
            "target_only_count": len(
                target_index[table].keys() - source_index[table].keys()
            ),
            "conflicting_count": len(conflicts),
            "conflicting_keys": _key_sample(conflicts),
            "blocked_count": len(blocked),
            "blocked_reasons": dict(sorted(reasons.items())),
            "blocked_keys": _key_sample(sorted(blocked, key=repr)),
            "insertable_count": len(insertable[table]),
        }

    return {"tables": tables, "insertable": insertable}


def _key_sample(keys: Sequence[tuple[Any, ...]]) -> list[str]:
    """Bounded, HASHED primary keys.

    The raw key is deliberately not printed. ``session_id`` is a durable
    tenant-linked conversation identifier, and ``confirmation_id`` is
    caller-supplied with no UUID enforcement, so it can carry identifying text.
    A truncated SHA-256 still lets an operator locate a row (hash the candidate
    id and match) while the receipt itself discloses nothing.
    """
    sample = []
    for key in list(keys)[:_KEY_SAMPLE_LIMIT]:
        joined = ":".join(str(part) for part in key)
        sample.append(hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16])
    return sample


def _missing_source_rows(
    source: Mapping[str, Sequence[Mapping[str, Any]]],
    target: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, list[Mapping[str, Any]]]:
    """Return the source rows that are absent from the target AND insertable."""
    return _analyze(source, target)["insertable"]


def _target_only_counts(
    source: Mapping[str, Sequence[Mapping[str, Any]]],
    target: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, int]:
    source_index = _indexed_snapshot(source, side="SQLite")
    target_index = _indexed_snapshot(target, side="PostgreSQL")
    return {
        table: len(target_index[table].keys() - source_index[table].keys())
        for table in TABLE_COLUMNS
    }


def _insert_value(kind: str, value: Any) -> Any:
    """Render one normalized value for the parameterized INSERT.

    JSON columns carry their ORIGINAL TEXT straight through to ``%s::jsonb``.
    Re-serializing a parsed object here would rewrite the value: every JSON
    number would pass through a binary float, so a source holding
    ``0.10000000000000001`` would be backfilled as ``0.1``.

    A JSON column holding SQL NULL is inserted as SQL NULL, exactly as
    session_store's own ``_pg_create_approval`` does (``json.dumps(params) if
    params is not None else None``); the two must not disagree. The JSON literal
    ``null`` is the text ``"null"`` and inserts as ``'null'::jsonb``.
    """
    return value


def _insert_snapshot(
    connection: Any, snapshot: Mapping[str, Sequence[Mapping[str, Any]]]
) -> dict[str, int]:
    """Insert missing rows. No update path, no delete path.

    Iterates ``TABLE_COLUMNS`` in declaration order, which puts ``app_sessions``
    before ``app_session_events`` so the ON DELETE CASCADE foreign key is
    satisfied.

    ``ON CONFLICT DO NOTHING`` is what makes this safe against a live
    dual-writing service: a row that lands in PostgreSQL between the snapshot
    and this insert is left exactly as the app wrote it, never overwritten.
    Under SERIALIZABLE the transaction more often aborts loudly than swallows
    such a row, and where it does swallow one the post-insert re-analysis leaves
    it counted as source-only rather than reconciled. Either way the run does
    not report success; it does not necessarily report it as a *conflict*.
    """
    inserted: dict[str, int] = {}
    for table, columns in TABLE_COLUMNS.items():
        rows = snapshot.get(table) or ()
        placeholders = ",".join(
            "%s::jsonb" if kind == JSON else "%s" for kind in columns.values()
        )
        statement = (
            f"INSERT INTO {table} ({','.join(columns)}) VALUES ({placeholders})"
            " ON CONFLICT DO NOTHING"
        )
        count = 0
        for row in rows:
            values = tuple(
                _insert_value(kind, row[column]) for column, kind in columns.items()
            )
            count += connection.execute(statement, values).rowcount
        inserted[table] = count
    return inserted


def _source_needs_bootstrap(path: Path) -> bool:
    """True only when a legacy table is absent; probed through a read-only handle.

    Missing COLUMNS never need the bootstrap (the snapshot reads them as NULL),
    so a source the app already maintains is never opened writable.
    """
    if not path.exists():
        return True
    connection = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)
    try:
        found = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        connection.close()
    return not set(LEGACY_TABLES.values()) <= found


def reconcile(*, sqlite_path: Path, mode: str, apply: bool = False) -> dict[str, Any]:
    """``backfill`` inserts only with ``apply``; without it, a read-only dry run."""
    if mode not in ("backfill", "parity"):
        raise RuntimeError(f"unsupported mode {mode!r}")
    if apply and mode != "backfill":
        raise RuntimeError("--apply is only valid with --mode backfill")
    writes = mode == "backfill" and apply
    if writes and _source_needs_bootstrap(sqlite_path):
        _ensure_source_schema(sqlite_path)
    source = _sqlite_snapshot(sqlite_path)
    source_digest = authority_digest(source)
    database = _platform_db()
    database.assert_schema_current()
    read_only = not writes
    with database.transaction(
        isolation="repeatable read" if read_only else "serializable",
        read_only=read_only,
    ) as connection:
        _assert_target_columns(connection)
        if read_only:
            # Shared, so a concurrent backfill cannot interleave with this
            # snapshot while two parity runs remain free to overlap.
            connection.execute("SELECT pg_advisory_xact_lock_shared(%s)", (_WRITE_FENCE,))
        else:
            connection.execute("SELECT pg_advisory_xact_lock(%s)", (_WRITE_FENCE,))
        target = _postgres_snapshot(connection)
        analysis = _analyze(source, target)
        inserted = {table: 0 for table in TABLE_COLUMNS}
        if writes and any(
            analysis["insertable"][table] for table in TABLE_COLUMNS
        ):
            inserted = _insert_snapshot(connection, analysis["insertable"])
            target = _postgres_snapshot(connection)
            analysis = _analyze(source, target)
        target_digest = authority_digest(target)
        # The two snapshots are NOT one atomic read: SQLite is snapshotted and
        # released before PostgreSQL is locked, and the live app holds no
        # advisory lock at all, so a legacy write that commits in between is
        # invisible to both halves. Left undetected that is a FALSE PASS -- the
        # app could commit a legacy approval and then fail before its PostgreSQL
        # mirror, and neither snapshot would contain it. Re-read the source
        # while still holding the target transaction: if its digest moved, the
        # source changed under the run and the comparison certifies a pair that
        # never coexisted. This narrows the window rather than closing it; only
        # writer quiescence closes it, and this command deliberately does not
        # quiesce a live service.
        source_after = _sqlite_snapshot(sqlite_path)
        source_stable = authority_digest(source_after) == source_digest
        tables = analysis["tables"]
        # An EMPTY source against a POPULATED target is the shape a destroyed
        # source takes, and on its own it reconciles trivially: every target row
        # is an expected target-only row, nothing is missing, exit 0. That is a
        # true statement about set inclusion and a worthless one about the
        # migration -- it proves only that the empty set is a subset.
        #
        # It is the exact state a deploy leaves behind wherever the legacy store
        # is task-local, which is where this command is most likely to be run
        # first. Reported as its own flag, and it withholds a clean exit unless
        # the caller passes --allow-empty-source, so a receipt can never be
        # manufactured out of a source that is simply gone.
        source_counts = authority_counts(source)
        target_counts_now = authority_counts(target)
        empty_source_populated_target = (
            not any(source_counts.values()) and any(target_counts_now.values())
        )
        reconciled = source_stable and all(
            entry["source_only_count"] == 0
            and entry["conflicting_count"] == 0
            and entry["invariant_violation_count"] == 0
            for entry in tables.values()
        )
        return {
            "schema": "leaf.sessions-authority-reconciliation.v2",
            "mode": mode,
            "dry_run": mode == "backfill" and not writes,
            "reconciled": reconciled,
            "source_stable": source_stable,
            "empty_source_populated_target": empty_source_populated_target,
            "parity": reconciled,
            "exact_equal": target_digest == source_digest,
            "inserted": inserted,
            "inserted_total": sum(inserted.values()),
            "source_counts": authority_counts(source),
            "source_digest": source_digest,
            "target_counts": authority_counts(target),
            "target_digest": target_digest,
            "target_only_counts": {
                table: entry["target_only_count"] for table, entry in tables.items()
            },
            "tables": tables,
        }


def default_sqlite_path() -> Path:
    """Resolve the legacy database exactly as the running app resolves it.

    ``session_store.DB_PATH`` is ``SESSIONS_DB`` if set, else
    ``server/sessions.db``. Hardcoding a path here would be wrong in one of the
    two live configurations: the deploy README documents
    ``SESSIONS_DB=/data/state/sessions.db``, but staging task definition
    ``leaf-platform-app-alt:27`` does not set it at all, so the app is serving
    from the task-local default. Reconciling the wrong file would report a clean
    parity against a database nothing writes.
    """
    return Path(_session_store().DB_PATH)


BASELINE_SELECTORS = ("LEAF_SESSIONS_STORE", "LEAF_SESSION_ANNEX_STORE")
BASELINE_TABLES = tuple(TABLE_COLUMNS) + (
    "app_session_checkpoints", "app_session_policies",
)


class BaselineError(RuntimeError):
    """Safe to report: messages contain field names, never provider values."""


def _baseline_call(field: str, operation: Any, deadline: float) -> Any:
    """Bound even injected providers without waiting for a stuck worker on exit.

    Providers must be read-only: a timed-out daemon may finish its read later.
    Real network requests also have transport-level timeouts and no retries.
    """
    remaining = min(10.0, deadline - time.monotonic())
    if remaining <= 0:
        raise BaselineError(f"{field}: total timeout")
    result: queue.Queue = queue.Queue(maxsize=1)

    def run() -> None:
        try:
            result.put((True, operation()))
        except Exception:  # Never propagate SDK/driver messages containing secrets.
            result.put((False, None))

    threading.Thread(target=run, daemon=True).start()
    try:
        ok, value = result.get(timeout=remaining)
    except queue.Empty:
        raise BaselineError(f"{field}: timeout") from None
    if not ok:
        raise BaselineError(f"{field}: unreadable observation")
    if time.monotonic() > deadline:
        raise BaselineError(f"{field}: total timeout")
    return value


class LiveBaselineProvider:
    """Read ECS/ECR/EFS/AWS Backup and the locally configured PostgreSQL.

    Run in the app's database environment. Cluster/service/container are explicit
    targets; no deployment or database bootstrap helper is ever invoked here.
    """

    def __init__(self, *, cluster: str, service: str, container: str, region: str | None):
        self.cluster, self.service, self.container = cluster, service, container
        self.region = region
        self._clients: dict[str, Any] = {}

    def _client(self, service: str) -> Any:
        import boto3
        from botocore.config import Config

        if service not in self._clients:
            self._clients[service] = boto3.client(
                service, region_name=self.region,
                config=Config(connect_timeout=5, read_timeout=5,
                              retries={"total_max_attempts": 1}),
            )
        return self._clients[service]

    def deployment(self) -> dict[str, Any]:
        ecs = self._client("ecs")
        response = ecs.describe_services(cluster=self.cluster, services=[self.service])
        if response.get("failures") or len(response["services"]) != 1:
            raise ValueError("service unavailable")
        service = response["services"][0]
        if (len(service["deployments"]) != 1 or service["pendingCount"] or
                not service["runningCount"] or
                service["desiredCount"] != service["runningCount"]):
            raise ValueError("deployment not steady")
        listing = ecs.list_tasks(cluster=self.cluster, serviceName=self.service,
                                 desiredStatus="RUNNING", maxResults=100)
        if listing.get("nextToken") or not listing["taskArns"]:
            raise ValueError("task pagination bound")
        tasks = ecs.describe_tasks(cluster=self.cluster, tasks=listing["taskArns"])
        if tasks.get("failures") or len(tasks["tasks"]) != service["runningCount"]:
            raise ValueError("incomplete tasks")
        digests = set()
        for task in tasks["tasks"]:
            if task["taskDefinitionArn"] != service["taskDefinition"]:
                raise ValueError("mixed revisions")
            # Runtime overrides cannot be mistaken for task-definition defaults.
            if any(c.get("environment") or c.get("environmentFiles")
                   for c in task.get("overrides", {}).get("containerOverrides", [])):
                raise ValueError("runtime environment override")
            app = [c for c in task["containers"] if c["name"] == self.container]
            if len(app) != 1 or app[0].get("lastStatus") != "RUNNING":
                raise ValueError("missing running app")
            digests.add(app[0]["imageDigest"])
        if len(digests) != 1:
            raise ValueError("mixed images")
        self.task_definition = ecs.describe_task_definition(
            taskDefinition=service["taskDefinition"])["taskDefinition"]
        apps = [c for c in self.task_definition["containerDefinitions"]
                if c["name"] == self.container]
        if len(apps) != 1:
            raise ValueError("app definition missing")
        self.app = apps[0]
        self._deployment = {"task_definition": service["taskDefinition"],
                            "revision": self.task_definition["revision"],
                            "image_digest": digests.pop(),
                            "tasks": sorted(listing["taskArns"])}
        return self._deployment

    def configuration(self) -> dict[str, Any]:
        """Fetch the config blob of the *running digest*, never a mutable tag."""
        from urllib.request import urlopen

        image = self.app["image"]
        registry, repository = image.split("/", 1)
        repository = repository.split("@", 1)[0].split(":", 1)[0]
        digest = self._deployment["image_digest"]
        manifest_response = self._client("ecr").batch_get_image(
            registryId=registry.split(".")[0], repositoryName=repository,
            imageIds=[{"imageDigest": digest}],
            acceptedMediaTypes=["application/vnd.docker.distribution.manifest.v2+json",
                                "application/vnd.oci.image.manifest.v1+json"],
        )
        if manifest_response.get("failures") or len(manifest_response["images"]) != 1:
            raise ValueError("image manifest unavailable")
        manifest_text = manifest_response["images"][0]["imageManifest"]
        if "sha256:" + hashlib.sha256(manifest_text.encode()).hexdigest() != digest:
            raise ValueError("manifest digest mismatch")
        manifest = json.loads(manifest_text)
        blob_digest = manifest["config"]["digest"]
        download = self._client("ecr").get_download_url_for_layer(
            registryId=registry.split(".")[0], repositoryName=repository,
            layerDigest=blob_digest,
        )
        with urlopen(download["downloadUrl"], timeout=5) as response:
            blob = response.read(1024 * 1024 + 1)
        if len(blob) > 1024 * 1024 or "sha256:" + hashlib.sha256(blob).hexdigest() != blob_digest:
            raise ValueError("config digest mismatch")
        defaults = dict(item.split("=", 1) for item in json.loads(blob)["config"]["Env"])
        environment = {item["name"]: item["value"] for item in self.app.get("environment", [])}
        if len(environment) != len(self.app.get("environment", [])):
            raise ValueError("duplicate environment entries")
        names = (*BASELINE_SELECTORS, "SESSIONS_DB")
        if self.app.get("environmentFiles") or any(
            item["name"] in names for item in self.app.get("secrets", [])
        ):
            raise ValueError("unresolved configuration source")
        effective = {}
        for name in names:
            if name in environment:
                effective[name] = {"value": environment[name], "source": "task_definition"}
            else:
                effective[name] = {"value": defaults[name], "source": "image_default"}
        self.environment = {**defaults, **environment}
        return effective

    def storage(self) -> dict[str, Any]:
        path = self.environment["SESSIONS_DB"]
        mounts = [m for m in self.app.get("mountPoints", [])
                  if path.startswith(m["containerPath"].rstrip("/") + "/")]
        if not mounts:
            raise ValueError("sessions path has no mount")
        mount = max(mounts, key=lambda m: len(m["containerPath"]))
        volume = next(v for v in self.task_definition["volumes"]
                      if v["name"] == mount["sourceVolume"])
        efs = volume["efsVolumeConfiguration"]
        access_point = efs["authorizationConfig"]["accessPointId"]
        ap = self._client("efs").describe_access_points(AccessPointId=access_point)["AccessPoints"]
        if len(ap) != 1 or ap[0]["FileSystemId"] != efs["fileSystemId"]:
            raise ValueError("EFS access point mismatch")
        fs = self._client("efs").describe_file_systems(FileSystemId=efs["fileSystemId"])["FileSystems"]
        if len(fs) != 1 or fs[0]["LifeCycleState"] != "available":
            raise ValueError("EFS unavailable")
        self.resource_arn = fs[0]["FileSystemArn"]
        return {"path": path, "file_system": efs["fileSystemId"],
                "access_point": access_point, "mount": mount["containerPath"],
                "root_directory": ap[0]["RootDirectory"]["Path"]}

    def postgres(self) -> dict[str, Any]:
        database = _platform_db()
        # Bind the queried database to this deployment, rather than accepting an
        # unrelated local DATABASE_URL as production evidence. Secrets stay in
        # memory and are never included in an exception or observation.
        deployed_url = self.environment.get("DATABASE_URL")
        references = [s["valueFrom"] for s in self.app.get("secrets", [])
                      if s["name"] == "DATABASE_URL"]
        if references:
            if len(references) != 1 or deployed_url:
                raise ValueError("ambiguous database configuration")
            reference = references[0]
            if ":secretsmanager:" in reference:
                parts = reference.split(":")
                args = {"SecretId": ":".join(parts[:7])}
                if len(parts) > 8 and parts[8]:
                    args["VersionStage"] = parts[8]
                if len(parts) > 9 and parts[9]:
                    args["VersionId"] = parts[9]
                deployed_url = self._client("secretsmanager").get_secret_value(**args)["SecretString"]
                if len(parts) > 7 and parts[7]:
                    deployed_url = json.loads(deployed_url)[parts[7]]
            else:
                deployed_url = self._client("ssm").get_parameter(
                    Name=reference, WithDecryption=True)["Parameter"]["Value"]
        if not deployed_url:
            raise ValueError("DATABASE_URL must be available in deployment environment")
        if deployed_url != database.get_database_url():
            raise ValueError("local database does not match deployment")
        with database.transaction(read_only=True, isolation="repeatable read") as conn:
            conn.execute("SET LOCAL statement_timeout = '5s'")
            conn.execute("SET LOCAL lock_timeout = '5s'")
            identity = conn.execute(
                "SELECT current_database() AS database, current_schema() AS schema, "
                "current_user AS username"
            ).fetchone()
            migrations = conn.execute(
                "SELECT name FROM leaf_schema_migrations ORDER BY name LIMIT 1001"
            ).fetchall()
            if len(migrations) > 1000:
                raise ValueError("migration bound")
            grants = {}
            for table in BASELINE_TABLES:
                grants[table] = {}
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                    row = conn.execute(
                        "SELECT has_table_privilege(current_user, %s, %s) AS allowed",
                        (identity["schema"] + "." + table, privilege),
                    ).fetchone()
                    grants[table][privilege] = row["allowed"]
            usage = conn.execute(
                "SELECT has_schema_privilege(current_user, current_schema(), 'USAGE') AS allowed"
            ).fetchone()["allowed"]
            return {"host": conn.info.host, "database": identity["database"],
                    "schema": identity["schema"], "user": identity["username"],
                    "migrations": [r["name"] for r in migrations],
                    "grants": grants, "schema_usage": usage,
                    "pool_max_size": database.pool_max_size_from_env(self.environment)}

    def backup(self) -> dict[str, Any]:
        points = []
        token = None
        for _ in range(10):
            args = {"ResourceArn": self.resource_arn, "MaxResults": 100}
            if token:
                args["NextToken"] = token
            response = self._client("backup").list_recovery_points_by_resource(**args)
            points.extend(p for p in response["RecoveryPoints"] if p["Status"] == "COMPLETED")
            token = response.get("NextToken")
            if not token:
                break
        if token or not points:
            raise ValueError("backup unavailable or pagination exceeded")
        latest = max(points, key=lambda p: p["CreationDate"])
        return {"identity": latest["RecoveryPointArn"],
                "time": latest["CreationDate"].astimezone(timezone.utc).isoformat()}


def _baseline_path(value: Any) -> PurePosixPath | PureWindowsPath | None:
    """Validate declared filesystem paths independently of the host OS."""
    if (not isinstance(value, str) or not value or len(value) > 2048 or
            "@" in value or "://" in value or re.search(r"[\x00-\x1f\x7f]", value)):
        return None
    windows = PureWindowsPath(value)
    path = windows if windows.is_absolute() else PurePosixPath(value)
    # The sole permitted colon belongs to an absolute Windows drive prefix.
    remainder = value[2:] if re.match(r"^[A-Za-z]:[\\/]", value) else value
    if not path.is_absolute() or ":" in remainder or ".." in path.parts:
        return None
    return path


def _baseline_validate(field: str, value: Any) -> None:
    """An exact output schema prevents accidental credential-bearing additions."""
    shapes = {
        "deployment": {"task_definition", "revision", "image_digest", "tasks"},
        "configuration": {*BASELINE_SELECTORS, "SESSIONS_DB"},
        "storage": {"path", "file_system", "access_point", "mount", "root_directory"},
        "postgres": {"host", "database", "schema", "user", "migrations", "grants",
                     "schema_usage", "pool_max_size"},
        "backup": {"identity", "time"},
    }
    if not isinstance(value, dict) or set(value) != shapes[field]:
        raise BaselineError(f"{field}: missing or unexpected fields")
    migration_names = {p.name for p in (ROOT / "platform" / "migrations").glob("*.sql")}

    path_fields = ({("SESSIONS_DB", "value")} if field == "configuration" else
                   {("path",), ("mount",), ("root_directory",)} if field == "storage" else set())

    def safe(item: Any, location: tuple = ()) -> bool:
        if location in path_fields:
            return _baseline_path(item) is not None
        if isinstance(item, dict):
            return all(safe(k) and safe(v, location + (k,)) for k, v in item.items())
        if isinstance(item, list):
            return bool(item) and all(safe(v) for v in item)
        if isinstance(item, str):
            # Names such as 0028_overlay_tokens.sql describe schema, not secrets.
            if item in migration_names:
                return True
            return bool(item) and len(item) <= 2048 and bool(re.fullmatch(r"[\w./:@+ =-]+", item)) and not re.search(
                r"(?i)(password|secret|token|credential|postgres(?:ql)?://|AKIA[0-9A-Z]{16})", item
            ) and not re.fullmatch(r"[A-Za-z0-9_+=-]{40,}", item)
        return isinstance(item, (bool, int))

    if not safe(value):
        raise BaselineError(f"{field}: invalid or credential-shaped value")
    if field == "deployment":
        if (type(value["revision"]) is not int or value["revision"] < 1 or
                not isinstance(value["task_definition"], str) or
                not isinstance(value["image_digest"], str) or
                not isinstance(value["tasks"], list) or
                not all(isinstance(task, str) for task in value["tasks"]) or
                not re.fullmatch(r"sha256:[0-9a-f]{64}", value["image_digest"]) or
                not value["task_definition"].endswith(":" + str(value["revision"]))):
            raise BaselineError("deployment.revision: inconsistent identity")
    if field == "configuration":
        for name, selected in value.items():
            if (not isinstance(selected, dict) or set(selected) != {"value", "source"} or
                    selected["source"] not in ("task_definition", "image_default")):
                raise BaselineError(f"configuration.{name}: missing source")
            if name in BASELINE_SELECTORS and selected["value"] not in (
                "legacy", "shadow", "dual_write", "dual_write_shadow", "postgres"
            ):
                raise BaselineError(f"configuration.{name}: invalid selector")
            if name == "SESSIONS_DB" and _baseline_path(selected["value"]) is None:
                raise BaselineError("configuration.SESSIONS_DB: invalid absolute path")
    if field == "storage":
        path, mount = _baseline_path(value["path"]), _baseline_path(value["mount"])
        if (not all(isinstance(v, str) for v in value.values()) or
                path is None or mount is None or mount not in path.parents or
                _baseline_path(value["root_directory"]) is None or
                not value["file_system"].startswith("fs-") or
                not value["access_point"].startswith("fsap-")):
            raise BaselineError("storage: inconsistent EFS mount")
    if field == "postgres":
        if (not all(isinstance(value[k], str) for k in ("host", "database", "schema", "user")) or
                not isinstance(value["migrations"], list) or
                not all(isinstance(m, str) for m in value["migrations"]) or
                len(value["migrations"]) != len(set(value["migrations"])) or
                not isinstance(value["grants"], dict)):
            raise BaselineError("postgres: invalid identity or migration evidence")
        grants = value["grants"]
        if (value["schema_usage"] is not True or set(grants) != set(BASELINE_TABLES) or
                any(set(g) != {"SELECT", "INSERT", "UPDATE", "DELETE"} or
                    any(v is not True for v in g.values()) for g in grants.values())):
            raise BaselineError("postgres.grants: missing effective grant")
        applied = value["migrations"]
        required = [name for name in migration_names
                    if name[:4] in {"0012", "0035", "0039", "0053", "0029"}]
        if not set(required).issubset(applied):
            raise BaselineError("postgres.migrations: missing required migration")
        if type(value["pool_max_size"]) is not int or value["pool_max_size"] < 1:
            raise BaselineError("postgres.pool_max_size: invalid limit")
    if field == "backup":
        try:
            if not isinstance(value["identity"], str):
                raise ValueError("invalid backup identity")
            stamp = datetime.fromisoformat(value["time"])
            if stamp.tzinfo is None or stamp > datetime.now(timezone.utc):
                raise ValueError("invalid backup time")
        except (TypeError, ValueError):
            raise BaselineError("backup.time: invalid timestamp") from None


def baseline(*, provider: Any, expected: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Collect only allowlisted observations; compare every expected identity leaf.

    Expected files are either a previous receipt or its flat observation values,
    with operator-supplied ``rpo`` and ``rto`` (positive seconds). Timestamps and
    the derived hash are excluded from comparisons and from the identity hash.
    """
    deadline = time.monotonic() + 120
    values: dict[str, Any] = {}
    observations = {}
    for field in ("deployment", "configuration", "storage", "postgres", "backup"):
        value = _baseline_call(field, getattr(provider, field), deadline)
        _baseline_validate(field, value)
        values[field] = value
        observations[field] = {"value": value, "observed_at": datetime.now(timezone.utc).isoformat()}
    again = _baseline_call("deployment", provider.deployment, deadline)
    if again != values["deployment"]:
        raise BaselineError("deployment: changed during observation")
    if values["configuration"]["SESSIONS_DB"]["value"] != values["storage"]["path"]:
        raise BaselineError("storage.path: inconsistent with configuration.SESSIONS_DB")
    expected_values = {}
    if expected is not None:
        if not isinstance(expected, Mapping):
            raise BaselineError("expected: invalid document")
        source = expected.get("observations", expected)
        if not isinstance(source, Mapping):
            raise BaselineError("expected.observations: invalid document")
        expected_values = {k: v["value"] if isinstance(v, dict) and
                           set(v) == {"value", "observed_at"} else v
                           for k, v in source.items() if k != "identity_hash"}
    for field in ("rpo", "rto"):
        value = expected_values.get(field)
        if expected is not None and (type(value) is not int or value <= 0):
            raise BaselineError(f"{field}: expected positive operator-supplied seconds")
        values[field] = value
        observations[field] = {"value": value, "observed_at": datetime.now(timezone.utc).isoformat()}
    mismatches = []

    def compare(path: str, actual: Any, wanted: Any) -> None:
        if isinstance(actual, dict) and isinstance(wanted, dict):
            for key in sorted(set(actual) | set(wanted)):
                # Unknown expected keys are untrusted input, too.
                label = key if key in actual else "unexpected_field"
                child = f"{path}.{label}" if path else label
                if key not in actual or key not in wanted:
                    mismatches.append(child)
                else:
                    compare(child, actual[key], wanted[key])
        elif actual != wanted:
            mismatches.append(path)

    if expected is not None:
        compare("", values, expected_values)
    # RPO is also a freshness bound on the source backup, not merely a label.
    if values["rpo"] is not None:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(values["backup"]["time"])).total_seconds()
        if age > values["rpo"]:
            mismatches.append("backup.time: exceeds rpo")
    encoded = json.dumps(values, sort_keys=True, separators=(",", ":"))
    return {"observations": observations,
            "identity_hash": hashlib.sha256(encoded.encode()).hexdigest(),
            "mismatches": mismatches, "matched": not mismatches}


ANNEX_BATCH_ROWS = 500
ANNEX_BATCH_BYTES = 64 * 1024 * 1024
_ANNEX_MAX_BYTES = ANNEX_BATCH_BYTES
_ANNEX_DEADLINE_SECONDS = 15 * 60
_ANNEX_APPROVAL_RE = re.compile(r"[a-z0-9][a-z0-9-]{3,39}")
_ANNEX_PRODUCTION_SESSIONS_MODES = frozenset(("dual_write", "dual_write_shadow"))


@functools.lru_cache(maxsize=1)
def _annex_policies() -> frozenset:
    """The app's own policy vocabulary (0029 plus 0124's ``studio_direct``).

    Read from ``session_policy.POLICIES`` rather than restated here: a copy
    went stale when 0124 widened the CHECK, and every annex run against a
    current schema then refused with "CHECK unavailable".
    """
    server_dir = str(ROOT / "server")
    if server_dir not in sys.path:
        sys.path.insert(0, server_dir)
    from session_policy import POLICIES

    return frozenset(POLICIES)


class AnnexError(RuntimeError):
    """Only fixed messages/manifest identifiers may cross the CLI boundary."""


def _annex_manifests() -> tuple:
    server_dir = str(ROOT / "server")
    if server_dir not in sys.path:
        sys.path.insert(0, server_dir)
    from session_annex import ANNEX_MANIFESTS

    return ANNEX_MANIFESTS


def _annex_check_deadline(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise AnnexError("annex: total deadline exceeded; transaction rolled back")


def _annex_execute(connection: Any, deadline: float, sql: str, params: tuple = ()) -> Any:
    _annex_check_deadline(deadline)
    result = connection.execute(sql, params)
    _annex_check_deadline(deadline)
    return result


def _annex_size_guard(byte_length: int) -> None:
    # Reserve metadata space and charge for Unicode, encoding, both stores,
    # serialization and iterator overlap, for individual rows AND whole batches.
    if byte_length * 16 + 4096 > _annex_byte_budget():
        raise AnnexError("annex: oversized row exceeds buffer budget")


def _annex_byte_budget() -> int:
    return min(ANNEX_BATCH_BYTES, _ANNEX_MAX_BYTES) - 1024 * 1024


def _annex_row_size_guard(byte_length: int, manifest: Any, key: Any, side: str) -> None:
    try:
        _annex_size_guard(byte_length)
    except AnnexError as exc:
        # A huge primary key itself cannot be fetched just to diagnose it.
        # Other oversized rows can still identify their (small) key safely.
        exc.key_sample = {"table": manifest.target_table, "side": side,
                          "key_sha256": (hashlib.sha256(str(key).encode("utf-8")).hexdigest()
                                         if key is not None else None)}
        raise


def _annex_sample(entry: dict, category: str, key: Any, columns: Sequence[str] = ()) -> None:
    samples = entry["key_samples"][category]
    if len(samples) < _KEY_SAMPLE_LIMIT:
        encoded = b"NULL" if key is None else str(key).encode("utf-8")
        samples.append({"key_sha256": hashlib.sha256(encoded).hexdigest(),
                        "columns": list(columns)})


def _annex_hash_value(digest: Any, value: Any, pg_type: str = "text") -> None:
    if value is None:
        tag, encoded = b"n", b""
    elif pg_type == "double precision":
        tag, encoded = b"f", struct.pack(">d", float(value))
    elif pg_type == "bigint":
        tag, encoded = b"i", str(value).encode("ascii")
    else:
        tag, encoded = b"s", value.encode("utf-8")
    digest.update(tag)
    digest.update(struct.pack(">Q", len(encoded)))
    digest.update(encoded)


def _annex_invalid(manifest: Any, row: Mapping) -> list[str]:
    invalid = []
    for column in manifest.column_constraints:
        value = row[column.name]
        if value is None:
            bad = column.required
        elif column.pg_type == "text":
            # PostgreSQL text cannot represent NUL even though SQLite can.
            bad = not isinstance(value, str) or "\x00" in value
            if column.name == "policy":
                bad = bad or value not in _annex_policies()
        elif column.pg_type == "bigint":
            bad = type(value) is not int or not 0 <= value <= 2**63 - 1
        else:
            bad = type(value) not in (int, float) or not math.isfinite(value)
        if bad:
            invalid.append(column.name)
    return invalid


def _annex_source_execute(source: sqlite3.Connection, deadline: float,
                         sql: str, params: tuple = ()) -> sqlite3.Cursor:
    _annex_check_deadline(deadline)
    statement_deadline = min(deadline, time.monotonic() + 5)
    source.set_progress_handler(lambda: int(time.monotonic() >= statement_deadline), 1000)
    return source.execute(sql, params)


def _annex_source_present(source: sqlite3.Connection, table: str, deadline: float) -> bool:
    """True when ``table`` exists in the source under any object type.

    The legacy annex writers create their tables lazily on first use, so a
    production store that never took a checkpoint has no session_checkpoints
    table at all. Absent means zero rows; anything present (even a view) is
    checked in full and refused if malformed.
    """
    return _annex_source_execute(source, deadline,
        # SQLite object names are case-insensitive; a differently cased table is present.
        "SELECT 1 FROM sqlite_master WHERE name = ? COLLATE NOCASE LIMIT 1", (table,)).fetchone() is not None


def _annex_source_schema(source: sqlite3.Connection, manifests: tuple, deadline: float) -> dict:
    identities = {}
    for manifest in manifests:
        if not _annex_source_present(source, manifest.source_table, deadline):
            identities[manifest.source_table] = None  # never created: zero rows
            continue
        rows = _annex_source_execute(source, deadline, f"PRAGMA table_info({manifest.source_table})").fetchall()
        present = {row["name"] for row in rows}
        if not set(manifest.columns) <= present:
            raise AnnexError(f"annex: SQLite {manifest.source_table} missing manifest columns")
        primary = [row["name"] for row in rows if row["pk"]]
        if primary != [manifest.primary_key]:
            raise AnnexError(f"annex: SQLite {manifest.source_table} primary key differs")
        types = {row["name"]: row["type"].upper() for row in rows}
        expected_types = {"text": "TEXT", "bigint": "INTEGER", "double precision": "REAL"}
        if any(types[c.name] != expected_types[c.pg_type] for c in manifest.column_constraints):
            raise AnnexError(f"annex: SQLite {manifest.source_table} column types differ")
        ddl = _annex_source_execute(source, deadline,
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (manifest.source_table,),
        ).fetchone()
        if not ddl:
            raise AnnexError(f"annex: SQLite {manifest.source_table} is not a table")
        identities[manifest.source_table] = hashlib.sha256(ddl[0].encode("utf-8")).hexdigest()
    parent_columns = {row["name"] for row in _annex_source_execute(source, deadline, "PRAGMA table_info(sessions)")}
    if parent_columns and "session_id" not in parent_columns:
        raise AnnexError("annex: SQLite sessions parent schema unavailable")
    # The independent legacy annex writers can create their own tables before
    # any session exists. An absent parent table makes every annex row an
    # orphan; it must not turn the corrected orphan rule back into an abort.
    parent_ddl = _annex_source_execute(source, deadline,
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'sessions'").fetchone()
    identities["sessions"] = (hashlib.sha256(parent_ddl[0].encode("utf-8")).hexdigest()
                               if parent_ddl else None)
    return identities


def _annex_batches(source: sqlite3.Connection, manifest: Any, deadline: float) -> Iterator[list[dict]]:
    table, key = manifest.source_table, manifest.primary_key
    if not _annex_source_present(source, table, deadline):
        return  # a lazily created table that was never created holds zero rows
    size = " + ".join(f"coalesce(length(CAST({c} AS BLOB)), 0)" for c in manifest.columns)
    # The CASE also prevents fetching an oversized PRIMARY KEY whole. Stream
    # metadata so 500 individually legal large keys cannot overflow the budget.
    last = None
    while True:
        _annex_check_deadline(deadline)
        predicate = f"{key} IS NOT NULL"
        params = ()
        if last is not None:
            predicate += f" AND {key} COLLATE BINARY > ?"
            params = (last,)
        metadata = _annex_source_execute(source, deadline,
            f"SELECT CASE WHEN coalesce(length(CAST({key} AS BLOB)), 0) * 16 + 4096 <= ?"
            f" THEN {key} END AS key,"
            f" ({size}) AS byte_length FROM {table} WHERE {predicate}"
            f" ORDER BY {key} COLLATE BINARY LIMIT {ANNEX_BATCH_ROWS}",
            (_annex_byte_budget(),) + params,
        )
        keys, charged = [], 0
        for item in metadata:
            cost = item["byte_length"] * 16 + 4096
            if keys and charged + cost > _annex_byte_budget():
                break
            _annex_row_size_guard(item["byte_length"], manifest, item["key"], "sqlite")
            keys.append(item["key"])
            charged += cost
        metadata.close()
        if not keys:
            break
        last = keys[-1]
        rows = _annex_source_execute(source, deadline,
            f"SELECT {','.join(manifest.columns)} FROM {table}"
            f" WHERE {key} COLLATE BINARY IN ({','.join('?' for _ in keys)})"
            f" ORDER BY {key} COLLATE BINARY", tuple(keys),
        ).fetchall()
        yield [dict(row) for row in rows]


def _annex_rows(source: sqlite3.Connection, manifest: Any, deadline: float) -> Iterator[dict]:
    for batch in _annex_batches(source, manifest, deadline):
        yield from batch


def _annex_target_schema(connection: Any, manifests: tuple, deadline: float) -> dict:
    tables = [m.target_table for m in manifests]
    columns = _annex_execute(connection, deadline,
        "SELECT table_name, column_name, data_type, is_nullable"
        " FROM information_schema.columns WHERE table_schema = current_schema()"
        " AND table_name = ANY(%s) ORDER BY table_name, ordinal_position LIMIT 100",
        (tables,)).fetchall()
    constraints = _annex_execute(connection, deadline,
        "SELECT t.relname AS table_name, c.contype, c.convalidated,"
        " pg_get_constraintdef(c.oid) AS definition,"
        " ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY AS k(num, ord)"
        " JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.num"
        " ORDER BY k.ord) AS columns"
        " FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid"
        " JOIN pg_namespace n ON n.oid = t.relnamespace"
        " WHERE n.nspname = current_schema() AND t.relname = ANY(%s)"
        " AND c.contype IN ('p', 'c', 'f') ORDER BY t.relname, c.conname LIMIT 100",
        (tables,)).fetchall()
    for manifest in manifests:
        found = {r["column_name"]: r for r in columns if r["table_name"] == manifest.target_table}
        for column in manifest.column_constraints:
            actual = found.get(column.name)
            if (not actual or actual["data_type"] != column.pg_type or
                    actual["is_nullable"] != ("NO" if column.required else "YES")):
                raise AnnexError(f"annex: PostgreSQL {manifest.target_table}.{column.name} schema differs; apply 0029")
        checks = [r for r in constraints if r["table_name"] == manifest.target_table]
        primary = [list(r["columns"]) for r in checks if r["contype"] == "p"]
        if primary != [[manifest.primary_key]] or any(
            r["contype"] == "f" or not r["convalidated"] for r in checks
        ):
            raise AnnexError(f"annex: PostgreSQL {manifest.target_table} constraints differ")
        definitions = [re.sub(r'[\s()"]', '', r["definition"])
                       for r in checks if r["contype"] == "c"]
        if manifest.primary_key == "checkpoint_id":
            valid_check = any(d in ("CHECKtranscript_seq>=0", "CHECKtranscript_seq>=0::bigint")
                              for d in definitions)
        else:
            policies = _annex_policies()
            shape = "CHECKpolicy=ANYARRAY[" + ",".join("V" for _ in policies) + "]"
            valid_check = any(
                re.sub(r"'[^']*'::text", "V", d) == shape and
                set(re.findall(r"'([^']*)'", d)) == policies for d in definitions)
        if not valid_check:
            raise AnnexError(f"annex: PostgreSQL {manifest.target_table} CHECK unavailable")
    identity = dict(_annex_execute(connection, deadline,
        "SELECT current_database() AS database, current_schema() AS schema,"
        " current_user AS role").fetchone())
    identity["schema_sha256"] = hashlib.sha256(json.dumps(
        {"columns": [dict(r) for r in columns], "constraints": [dict(r) for r in constraints]},
        sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    return identity


def _annex_target_batch(connection: Any, manifest: Any, keys: list[str], deadline: float) -> dict:
    size = " + ".join(f"coalesce(octet_length({c}::text), 0)" for c in manifest.columns)
    # The window total guards every payload column on the server, BEFORE the
    # driver receives any full rows. Even an oversized target stays bounded.
    payload_columns = [c for c in manifest.columns if c != manifest.primary_key]
    columns = manifest.primary_key + ',' + ','.join(
        f"CASE WHEN batch_bytes <= %s THEN {c} END AS {c}" for c in payload_columns)
    rows = _annex_execute(connection, deadline,
        f"SELECT byte_length,batch_bytes,{columns} FROM ("
        f"SELECT {','.join(manifest.columns)}, ({size}) AS byte_length,"
        f" sum(({size}) * 16 + 4096) OVER () AS batch_bytes"
        f" FROM {manifest.target_table} WHERE {manifest.primary_key} = ANY(%s)"
        f") AS bounded_annex", (_annex_byte_budget(),) * len(payload_columns) + (keys,)).fetchall()
    result = {}
    for row in rows:
        key = row[manifest.primary_key]
        _annex_row_size_guard(row["byte_length"], manifest, key or keys[0], "postgres")
        if row["batch_bytes"] > _annex_byte_budget():
            raise AnnexError("annex: oversized row exceeds buffer budget")
        result[key] = {c: row[c] for c in manifest.columns}
    return result


def _annex_differences(manifest: Any, source: Mapping, target: Mapping) -> list[str]:
    differences = []
    for column in manifest.column_constraints:
        left, right = source[column.name], target[column.name]
        if column.pg_type == "double precision" and left is not None and right is not None:
            equal = (type(right) is float and math.isfinite(right) and
                     struct.pack(">d", float(left)) == struct.pack(">d", right))
        else:
            equal = type(left) is type(right) and left == right
        if not equal:
            differences.append(column.name)
    return differences


@contextmanager
def _annex_transaction(database: Any, apply: bool, deadline: float) -> Iterator[Any]:
    _annex_check_deadline(deadline)
    # The general transaction helper uses the pool's default acquisition
    # timeout. Bound acquisition too, without any background writer that could
    # survive a timeout and commit after the caller has reported failure.
    with database.get_pool().connection(timeout=min(5.0, deadline - time.monotonic())) as connection:
        with connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL " + (
                "SERIALIZABLE READ WRITE" if apply else "REPEATABLE READ READ ONLY"))
            connection.execute("SET LOCAL lock_timeout = '5s'")
            connection.execute("SET LOCAL statement_timeout = '5s'")
            yield connection
            _annex_check_deadline(deadline)


def _annex_selector(name: str) -> str:
    # Same parse as session_annex.store_mode() and session_store._store_mode():
    # absent means legacy, values are stripped and lowercased, typos refuse.
    value = os.environ.get(name, "legacy").strip().lower()
    server_dir = str(ROOT / "server")
    if server_dir not in sys.path:
        sys.path.insert(0, server_dir)
    from session_annex import STORE_MODES

    if value not in STORE_MODES:
        raise AnnexError(f"annex: production refused; {name} is not a supported store mode")
    return value


def _annex_production_guard(sqlite_path: Path, apply: bool, approval: str | None) -> dict:
    """Refuse a production annex backfill unless the live posture admits it.

    Runs before either store is opened. Fails closed on every missing input.
    Returns the observed selectors for the receipt.
    """
    if not apply or approval is None:
        raise AnnexError("annex: production requires --apply --approval ID")
    if not isinstance(approval, str) or not _ANNEX_APPROVAL_RE.fullmatch(approval):
        raise AnnexError("annex: production approval id must match [a-z0-9][a-z0-9-]{3,39}")
    configured = os.environ.get("SESSIONS_DB", "").strip()
    if not configured:
        raise AnnexError("annex: production refused; SESSIONS_DB is not set")
    if Path(configured).resolve() != Path(sqlite_path).resolve():
        raise AnnexError("annex: production refused; source is not the app's SESSIONS_DB")
    sessions_mode = _annex_selector("LEAF_SESSIONS_STORE")
    annex_mode = _annex_selector("LEAF_SESSION_ANNEX_STORE")
    if sessions_mode not in _ANNEX_PRODUCTION_SESSIONS_MODES:
        raise AnnexError("annex: production refused; LEAF_SESSIONS_STORE must be dual_write"
                         " or dual_write_shadow")
    if annex_mode != "legacy":
        raise AnnexError("annex: production refused; LEAF_SESSION_ANNEX_STORE must be legacy")
    return {"LEAF_SESSIONS_STORE": sessions_mode, "LEAF_SESSION_ANNEX_STORE": annex_mode}


def _annex_source_fingerprint(source: sqlite3.Connection, manifests: tuple, deadline: float) -> str:
    """Recompute the source digest exactly as reconcile_annex builds it.

    Only meaningful after validation found zero invalid rows (any invalid row
    aborts first), so every row contributes. NULL primary keys are counted in
    the per-table total, so one appearing later changes the fingerprint.
    """
    digest = hashlib.sha256(b"leaf.annex.source.v1\x00")
    for manifest in manifests:
        digest.update(b"T")
        _annex_hash_value(digest, manifest.source_table)
        for column in manifest.columns:
            _annex_hash_value(digest, column)
        scanned = _annex_source_execute(source, deadline,
            f"SELECT count(*) FROM {manifest.source_table} WHERE {manifest.primary_key} IS NULL"
        ).fetchone()[0] if _annex_source_present(source, manifest.source_table, deadline) else 0
        for batch in _annex_batches(source, manifest, deadline):
            for row in batch:
                scanned += 1
                if _annex_invalid(manifest, row):
                    # Never equal to the validated digest: an invalid row aborted that run.
                    digest.update(b"X")
                    continue
                digest.update(b"R")
                for column in manifest.column_constraints:
                    _annex_hash_value(digest, row[column.name], column.pg_type)
        digest.update(b"E")
        digest.update(struct.pack(">Q", scanned))
    return digest.hexdigest()


def _annex_open_source(sqlite_path: Path, deadline: float) -> sqlite3.Connection:
    source = sqlite3.connect(sqlite_path.resolve().as_uri() + "?mode=ro", uri=True,
                             timeout=min(5.0, max(0.0, deadline - time.monotonic())))
    source.row_factory = sqlite3.Row
    return source


def _annex_assert_source_stable(sqlite_path: Path, identity: tuple, manifests: tuple,
                                expected: str, deadline: float) -> None:
    """The maintained source fence: SQLite must still be the snapshot we compared.

    A fresh read-only handle sees every commit since the snapshot opened, so a
    legacy annex write during the run moves the digest and the PostgreSQL
    transaction rolls back instead of certifying a pair that never coexisted.
    """
    stat = sqlite_path.resolve().stat()
    if (stat.st_dev, stat.st_ino) != identity:
        raise AnnexError("annex: SQLite source identity changed; transaction rolled back")
    fresh = _annex_open_source(sqlite_path, deadline)
    try:
        _annex_source_execute(fresh, deadline, "PRAGMA query_only = ON")
        _annex_source_execute(fresh, deadline, "BEGIN")
        current = _annex_source_fingerprint(fresh, manifests, deadline)
    finally:
        fresh.close()
    if current != expected:
        raise AnnexError("annex: SQLite source changed during the run; transaction rolled back")


def reconcile_annex(*, sqlite_path: Path, apply: bool = False,
                    production: bool = False, approval: str | None = None,
                    refresh: bool = False) -> dict:
    """Frozen source, complete validation, complete comparison, then inserts.

    Every apply holds both target tables in SHARE ROW EXCLUSIVE mode and, before
    COMMIT, proves the SQLite source unchanged (``_annex_assert_source_stable``).
    Production additionally passes ``_annex_production_guard`` before any store
    opens: an approval id, the app's own SESSIONS_DB, sessions mirrored
    (dual_write or dual_write_shadow) and the annex still on legacy.

    ``refresh`` (production only) is the recovery for drift after an earlier
    backfill: ``set_policy`` updates a SQLite row in place, which an insert-only
    re-run can only report as a conflict. Because the fence proves the annex is
    still ``legacy`` (nothing serving reads or writes the two target tables),
    refresh deletes both target tables' rows and re-inserts the whole validated
    source in the same locked transaction, under the same source fence.
    """
    if refresh and not production:
        raise AnnexError("annex: --refresh requires --production")
    selectors = _annex_production_guard(sqlite_path, apply, approval) if production else None
    deadline = time.monotonic() + _ANNEX_DEADLINE_SECONDS
    manifests = _annex_manifests()
    receipt = {"schema": "leaf.sessions-annex-backfill.v1", "mode": "backfill", "scope": "annex",
               "dry_run": not apply, "success": False, "inserted_total": 0,
               "production": production, "approval": approval if production else None,
               "selectors": selectors, "source_stable": None, "refresh": refresh,
               "source_digest": None, "schema_identities": {}, "tables": {}}
    for manifest in manifests:
        receipt["tables"][manifest.target_table] = {
            "scanned": 0, "insert": 0, "equal": 0, "conflict": 0, "invalid": 0, "orphan": 0,
            "inserted": 0, "deleted": 0, "key_samples": {k: [] for k in ("insert", "equal", "conflict", "invalid", "orphan")},
        }
    source = None
    try:
        _annex_check_deadline(deadline)
        stat = sqlite_path.resolve().stat()
        identity = (stat.st_dev, stat.st_ino)
        source = _annex_open_source(sqlite_path, deadline)
        _annex_source_execute(source, deadline, "PRAGMA query_only = ON")
        _annex_source_execute(source, deadline, "BEGIN")
        receipt["schema_identities"]["sqlite"] = _annex_source_schema(source, manifests, deadline)
        has_parents = receipt["schema_identities"]["sqlite"]["sessions"] is not None
        digest = hashlib.sha256(b"leaf.annex.source.v1\x00")
        for manifest in manifests:
            entry = receipt["tables"][manifest.target_table]
            digest.update(b"T")
            _annex_hash_value(digest, manifest.source_table)
            for column in manifest.columns:
                _annex_hash_value(digest, column)
            if receipt["schema_identities"]["sqlite"][manifest.source_table] is None:
                # Never created: zero rows, hashed as an empty table.
                digest.update(b"E")
                digest.update(struct.pack(">Q", 0))
                continue
            # SQLite TEXT PRIMARY KEY permits NULL. Count these explicitly;
            # the ordered non-NULL keyset below must never skip them silently.
            nulls = _annex_source_execute(source, deadline,
                f"SELECT count(*) FROM {manifest.source_table} WHERE {manifest.primary_key} IS NULL"
            ).fetchone()[0]
            entry["scanned"] += nulls
            entry["invalid"] += nulls
            entry["orphan"] = _annex_source_execute(source, deadline,
                f"SELECT count(*) FROM {manifest.source_table} AS annex" + (
                    " WHERE NOT EXISTS (SELECT 1 FROM sessions"
                    " WHERE sessions.session_id = annex.session_id)" if has_parents else "")
            ).fetchone()[0]
            if nulls:
                _annex_sample(entry, "invalid", None, (manifest.primary_key,))
            def validated_rows() -> Iterator[dict]:
                for batch in _annex_batches(source, manifest, deadline):
                    parents = set()
                    if has_parents:
                        parents = {r[0] for r in _annex_source_execute(source, deadline,
                            "SELECT session_id FROM sessions WHERE session_id IN (" +
                            ','.join('?' for _ in batch) + ")",
                            tuple(r["session_id"] for r in batch))}
                    for row in batch:
                        if row["session_id"] not in parents:
                            _annex_sample(entry, "orphan", row[manifest.primary_key])
                        yield row

            for row in validated_rows():
                entry["scanned"] += 1
                key = row[manifest.primary_key]
                invalid = _annex_invalid(manifest, row)
                if invalid:
                    entry["invalid"] += 1
                    _annex_sample(entry, "invalid", key, invalid)
                    continue
                digest.update(b"R")
                for column in manifest.column_constraints:
                    _annex_hash_value(digest, row[column.name], column.pg_type)
            digest.update(b"E")
            digest.update(struct.pack(">Q", entry["scanned"]))
        if any(e["invalid"] for e in receipt["tables"].values()):
            raise AnnexError("annex: invalid source rows; zero writes")
        receipt["source_digest"] = digest.hexdigest()
        _annex_check_deadline(deadline)
        database = _platform_db()
        # Disk-backed batches keep memory bounded without a third source scan.
        # The spool is private, automatically removed, and never a receipt.
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as pending, \
                _annex_transaction(database, apply, deadline) as connection:
            if apply:
                # Unlike an advisory lock, this protects against writers that
                # do not cooperate with this tool. Lock before the PG snapshot.
                _annex_execute(connection, deadline,
                    "LOCK TABLE " + ",".join(m.target_table for m in manifests) +
                    " IN SHARE ROW EXCLUSIVE MODE")
            receipt["schema_identities"]["postgres"] = _annex_target_schema(connection, manifests, deadline)
            if refresh:
                # Safe only because the production guard proved the annex selector
                # is legacy: no serving path reads or writes these tables.
                for manifest in manifests:
                    receipt["tables"][manifest.target_table]["deleted"] = _annex_execute(
                        connection, deadline, f"DELETE FROM {manifest.target_table}").rowcount
            for manifest_index, manifest in enumerate(manifests):
                entry = receipt["tables"][manifest.target_table]
                for batch in _annex_batches(source, manifest, deadline):
                    targets = _annex_target_batch(connection, manifest,
                        [r[manifest.primary_key] for r in batch], deadline)
                    missing = []
                    for row in batch:
                        key = row[manifest.primary_key]
                        target = targets.get(key)
                        differences = _annex_differences(manifest, row, target) if target is not None else []
                        category = "insert" if target is None else ("conflict" if differences else "equal")
                        entry[category] += 1
                        _annex_sample(entry, category, key, differences)
                        if target is None and apply:
                            missing.append(row)
                    if missing:
                        pending.write(json.dumps([manifest_index, missing], ensure_ascii=False) + "\n")
                    del targets, missing, batch
            if any(e["conflict"] for e in receipt["tables"].values()):
                raise AnnexError("annex: target conflicts; whole transaction aborted; zero writes")
            if apply:
                pending.seek(0)
                for line in pending:
                    _annex_check_deadline(deadline)
                    manifest_index, batch = json.loads(line)
                    manifest = manifests[manifest_index]
                    placeholders = ",".join("%s" for _ in manifest.columns)
                    _annex_execute(connection, deadline,
                        f"INSERT INTO {manifest.target_table} ({','.join(manifest.columns)})"
                        " VALUES " + ','.join(f"({placeholders})" for _ in batch),
                        tuple(row[c] for row in batch for c in manifest.columns))
                    receipt["tables"][manifest.target_table]["inserted"] += len(batch)
                    del line, batch
                # Still inside the PostgreSQL transaction and its table locks.
                receipt["source_stable"] = False
                _annex_assert_source_stable(sqlite_path, identity, manifests,
                                            receipt["source_digest"], deadline)
                receipt["source_stable"] = True
            _annex_check_deadline(deadline)
        # Only count committed inserts after the transaction context exits.
        receipt["inserted_total"] = sum(e["inserted"] for e in receipt["tables"].values())
        receipt["success"] = True
    except Exception as exc:
        receipt["error"] = str(exc) if isinstance(exc, AnnexError) else "annex: database operation failed; transaction rolled back"
        if isinstance(exc, AnnexError) and hasattr(exc, "key_sample"):
            receipt["failure_key"] = exc.key_sample
        for entry in receipt["tables"].values():
            entry["inserted"] = 0
            entry["deleted"] = 0
    finally:
        if source is not None:
            source.close()
    return receipt


_PARITY_MAX_BYTES = 64 * 1024 * 1024
_PARITY_DEADLINE_SECONDS = 15 * 60
_PARITY_ENCODING = "typed-length-prefixed-v1; json=tagged-decimal-sorted-keys-last-wins"


class ParityError(RuntimeError):
    """Fixed diagnostics only: never propagate database values or credentials."""


def _parity_tables() -> dict[str, dict]:
    tables = {
        table: {"source": LEGACY_TABLES[table], "columns": dict(columns),
                "keys": _PRIMARY_KEYS[table], "required": _TARGET_NOT_NULL[table]}
        for table, columns in TABLE_COLUMNS.items()
    }
    kinds = {"text": TEXT, "bigint": INT, "double precision": FLOAT}
    for manifest in _annex_manifests():
        tables[manifest.target_table] = {
            "source": manifest.source_table,
            "columns": {c.name: kinds[c.pg_type] for c in manifest.column_constraints},
            "keys": (manifest.primary_key,),
            "required": tuple(c.name for c in manifest.column_constraints if c.required),
            # Lazily created by the legacy annex writers: absent means zero rows.
            "optional_source": True,
        }
    return tables


def _parity_frame(value: bytes) -> bytes:
    return struct.pack(">Q", len(value)) + value


def _parity_raw(value: Any) -> bytes:
    # Also frames invalid database values deterministically. No repr(), which
    # could hide a type distinction or introduce a process-specific identity.
    if value is None:
        return b"n"
    if type(value) is bool:
        return b"b" + bytes((value,))
    if type(value) is int:
        return b"i" + str(value).encode("ascii")
    if type(value) is float:
        return b"f" + struct.pack(">d", value)
    if type(value) is str:
        return b"t" + value.encode("utf-8", errors="surrogatepass")
    if isinstance(value, bytes):
        return b"x" + value
    raise ParityError("parity: unsupported database value type")


def _parity_value(kind: str, value: Any) -> tuple[bytes, bool]:
    """Canonical bytes and validity, without lossy coercions or tolerances."""
    if value is None:
        return b"n", True
    if kind == TEXT and type(value) is str and "\x00" not in value:
        return b"t" + value.encode("utf-8"), True
    if kind == INT and type(value) is int and -2**63 <= value < 2**63:
        return b"i" + str(value).encode("ascii"), True
    if kind == BOOL and (type(value) is bool or type(value) is int and value in (0, 1)):
        return b"b" + bytes((bool(value),)), True
    if kind == FLOAT and type(value) in (int, float) and math.isfinite(value):
        return b"f" + struct.pack(">d", float(value)), True
    if kind == JSON and type(value) is str:
        try:
            canonical = _canonical_json(_json_scalars(value))
            return b"j" + json.dumps(canonical, separators=(",", ":"), ensure_ascii=True).encode("ascii"), True
        except (ValueError, TypeError, RecursionError):
            pass
    return b"!" + _parity_frame(kind.encode("ascii")) + _parity_raw(value), False


def _parity_encode_row(spec: Mapping, row: Mapping) -> tuple[tuple[bytes, ...], list[str]]:
    encoded, invalid = [], []
    for column, kind in spec["columns"].items():
        value = row[column]
        canonical, valid = _parity_value(kind, value)
        if not valid or value is None and column in spec["required"]:
            invalid.append(column)
        encoded.append(canonical)
    for column in ("last_seq", "turn_count", "transcript_seq"):
        if column in row and type(row[column]) is int and row[column] < 0:
            invalid.append(column)
    if "seq" in row and type(row["seq"]) is int and row["seq"] <= 0:
        invalid.append("seq")
    if row.get("consumed") in (1, True) and row.get("decided") not in (1, True):
        invalid.append("consumed")
    if "policy" in row and row["policy"] not in _annex_policies():
        invalid.append("policy")
    return tuple(encoded), invalid


def _parity_key(spec: Mapping, row: Mapping) -> tuple:
    # SQLite's storage-class order, then BINARY/C text order. Invalid keys must
    # still be consumed, counted and hashed; Python cannot compare NULL to str.
    def ordered(value: Any) -> tuple:
        if value is None:
            return (0, 0)
        if type(value) in (int, float, bool):
            return (1, value)
        if type(value) is str:
            return (2, value.encode("utf-8"))
        if isinstance(value, bytes):
            return (3, value)
        raise ParityError("parity: unsupported primary key type")
    return tuple(ordered(row[k]) for k in spec["keys"])


def _parity_key_hash(spec: Mapping, row: Mapping) -> str:
    digest = hashlib.sha256(b"leaf.parity.key.v1\x00")
    for key in spec["keys"]:
        digest.update(_parity_frame(_parity_raw(row[key])))
    return digest.hexdigest()


def _parity_size_guard(size: int) -> None:
    # Two live rows, driver/UTF-8 copies, exact Decimal JSON trees, recursive
    # type tags and encoded comparisons can coexist. Charge 512x on-disk bytes
    # and reserve 2 MiB for cursors, schemas and bounded hashed-key samples.
    # This deliberately rejects conservatively BEFORE fetching any row/key.
    if size * 512 + 4096 > _PARITY_MAX_BYTES - 2 * 1024 * 1024:
        raise ParityError("parity: oversized row exceeds buffer budget")


def _parity_schema(source: sqlite3.Connection, connection: Any,
                   tables: Mapping, deadline: float) -> None:
    target_columns = _annex_execute(connection, deadline,
        "SELECT table_name, column_name, data_type FROM information_schema.columns"
        " WHERE table_schema = current_schema() AND table_name = ANY(%s)"
        " ORDER BY table_name, ordinal_position LIMIT 200", (list(tables),)).fetchall()
    target_keys = _annex_execute(connection, deadline,
        "SELECT t.relname AS table_name, ARRAY(SELECT a.attname"
        " FROM unnest(c.conkey) WITH ORDINALITY AS k(num, ord)"
        " JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.num"
        " ORDER BY k.ord) AS columns FROM pg_constraint c"
        " JOIN pg_class t ON t.oid = c.conrelid"
        " JOIN pg_namespace n ON n.oid = t.relnamespace"
        " WHERE n.nspname = current_schema() AND t.relname = ANY(%s)"
        " AND c.contype = 'p' ORDER BY t.relname LIMIT 10", (list(tables),)).fetchall()
    # INT is a value contract: turn_count is PostgreSQL INTEGER, whereas seq,
    # last_seq and transcript_seq are BIGINT. Both drivers return exact ints.
    pg_types = {TEXT: ("text",), FLOAT: ("double precision",), INT: ("bigint", "integer"),
                BOOL: ("boolean",), JSON: ("jsonb",)}
    sqlite_types = {TEXT: "TEXT", FLOAT: "REAL", INT: "INTEGER", BOOL: "INTEGER", JSON: "TEXT"}
    for table, spec in tables.items():
        if spec.get("optional_source") and not _annex_source_present(source, spec["source"], deadline):
            source_columns = None  # never created: compared as an empty table
        else:
            source_columns = _annex_source_execute(source, deadline,
                f"PRAGMA table_info({spec['source']})").fetchmany(201)
        if source_columns is not None:
            found = {r["name"]: r for r in source_columns}
            if any(c not in found or found[c]["type"].upper() != sqlite_types[k]
                   for c, k in spec["columns"].items()):
                raise ParityError(f"parity: SQLite {spec['source']} missing columns or wrong types")
            keys = tuple(r["name"] for r in sorted(source_columns, key=lambda r: r["pk"]) if r["pk"])
            if keys != spec["keys"]:
                raise ParityError(f"parity: SQLite {spec['source']} primary key differs")
        found_pg = {r["column_name"]: r["data_type"] for r in target_columns if r["table_name"] == table}
        if any(found_pg.get(c) not in pg_types[k] for c, k in spec["columns"].items()):
            raise ParityError(f"parity: PostgreSQL {table} missing columns or wrong types")
        if [tuple(r["columns"]) for r in target_keys if r["table_name"] == table] != [spec["keys"]]:
            raise ParityError(f"parity: PostgreSQL {table} primary key differs")


def _parity_rows(connection: Any, table: str, spec: Mapping,
                 deadline: float, *, sqlite: bool) -> Iterator[dict]:
    """One-row ordered keyset batches, size metadata before any payload fetch.

    SQLite's rowid breaks ties for invalid NULL primary keys (SQLite permits
    several), so even those rows cannot be silently skipped. It is a locator,
    never a compared column. PostgreSQL enforces non-NULL unique primary keys.
    """
    execute = _annex_source_execute if sqlite else _annex_execute
    name = spec["source"] if sqlite else table
    if sqlite and spec.get("optional_source") and not _annex_source_present(connection, name, deadline):
        return  # never created: zero rows
    mark = "?" if sqlite else "%s"
    collate = "BINARY" if sqlite else '"C"'
    keys = list(spec["keys"])
    ordered = [f"{k} COLLATE {collate}" if spec["columns"][k] == TEXT else k for k in keys]
    if sqlite:
        ordered.append("rowid")
    size = " + ".join(
        f"coalesce(length(CAST({c} AS BLOB)), 0)" if sqlite else
        f"coalesce(octet_length({c}::text), 0)" for c in spec["columns"])
    # Guard keys too: fetching a huge key just to enforce a size bound is late.
    selected_keys = ",".join(f"CASE WHEN ({size}) * 512 + 4096 <= {_PARITY_MAX_BYTES - 2 * 1024 * 1024}"
                             f" THEN {k} END AS {k}" for k in keys)
    last = None
    while True:
        _annex_check_deadline(deadline)
        params, alternatives = [], []
        if last is not None:
            for i, expression in enumerate(ordered):
                prefix = []
                for j in range(i):
                    prefix.append(f"{ordered[j]} " + (f"IS {mark}" if sqlite else f"IS NOT DISTINCT FROM {mark}"))
                    params.append(last[j])
                if last[i] is None:
                    prefix.append(f"{expression} IS NOT NULL")
                else:
                    prefix.append(f"{expression} > {mark}")
                    params.append(last[i])
                alternatives.append("(" + " AND ".join(prefix) + ")")
        where = " WHERE " + " OR ".join(alternatives) if alternatives else ""
        metadata = execute(connection, deadline,
            f"SELECT {selected_keys}, ({size}) AS byte_length" +
            (", rowid AS locator" if sqlite else "") + f" FROM {name}{where}"
            f" ORDER BY {','.join(ordered)} LIMIT 1", tuple(params)).fetchone()
        if metadata is None:
            return
        _parity_size_guard(metadata["byte_length"])
        last = tuple(metadata[k] for k in keys) + ((metadata["locator"],) if sqlite else ())
        selected = ",".join(f"{c}::text AS {c}" if not sqlite and k == JSON else c
                            for c, k in spec["columns"].items())
        predicate = "rowid = ?" if sqlite else " AND ".join(f"{k} = %s" for k in keys)
        row = execute(connection, deadline, f"SELECT {selected} FROM {name} WHERE {predicate} LIMIT 1",
                      (metadata["locator"],) if sqlite else last).fetchone()
        if row is None:
            raise ParityError("parity: snapshot row unavailable")
        yield dict(row)


def _parity_merge(table: str, spec: Mapping, source: Iterator[Mapping],
                  target: Iterator[Mapping], deadline: float) -> dict:
    # missing = source keys absent in target; extra = target keys absent in
    # source. Invalid counts are the union of invalid keys, with side counts
    # as well; invalid values never become ordinary column differences.
    entry = {"source_count": 0, "target_count": 0, "missing": 0, "extra": 0,
             "differing": 0, "invalid": 0, "source_invalid": 0, "target_invalid": 0,
             "column_differences": {c: 0 for c in spec["columns"]},
             "key_samples": {c: [] for c in ("missing", "extra", "differing", "invalid")}}
    digests = [hashlib.sha256(b"leaf.parity.table.v1\x00") for _ in range(2)]
    for digest in digests:
        digest.update(_parity_frame(table.encode("ascii")))
        for column, kind in spec["columns"].items():
            digest.update(_parity_frame(column.encode("ascii")))
            digest.update(_parity_frame(kind.encode("ascii")))
        for key in spec["keys"]:
            digest.update(_parity_frame(key.encode("ascii")))

    def sample(category: str, row: Mapping) -> None:
        samples = entry["key_samples"][category]
        if len(samples) < _KEY_SAMPLE_LIMIT:
            samples.append(_parity_key_hash(spec, row))

    def consume(row: Mapping, side: int) -> tuple:
        _annex_check_deadline(deadline)
        encoded, invalid = _parity_encode_row(spec, row)
        label = "target" if side else "source"
        entry[label + "_count"] += 1
        digests[side].update(b"R")
        for value in encoded:
            digests[side].update(_parity_frame(value))
        if invalid:
            entry[label + "_invalid"] += 1
        return encoded, invalid

    left, right = next(source, None), next(target, None)
    while left is not None or right is not None:
        _annex_check_deadline(deadline)
        order = (-1 if right is None else 1 if left is None else
                 (_parity_key(spec, left) > _parity_key(spec, right)) -
                 (_parity_key(spec, left) < _parity_key(spec, right)))
        if order == 0:
            a, bad_a = consume(left, 0)
            b, bad_b = consume(right, 1)
            if bad_a or bad_b:
                entry["invalid"] += 1
                sample("invalid", left)
            else:
                differences = [c for c, x, y in zip(spec["columns"], a, b) if x != y]
                if differences:
                    entry["differing"] += 1
                    sample("differing", left)
                    for column in differences:
                        entry["column_differences"][column] += 1
            left, right = next(source, None), next(target, None)
        else:
            row, side = (left, 0) if order < 0 else (right, 1)
            _, invalid = consume(row, side)
            category = "missing" if side == 0 else "extra"
            entry[category] += 1
            sample(category, row)
            if invalid:
                entry["invalid"] += 1
                sample("invalid", row)
            if side == 0:
                left = next(source, None)
            else:
                right = next(target, None)
    for side, label in enumerate(("source", "target")):
        digests[side].update(b"E" + struct.pack(">Q", entry[label + "_count"]))
        entry[label + "_digest"] = digests[side].hexdigest()
    return entry


def reconcile_parity(*, sqlite_path: Path) -> dict:
    """Full history exact equality of two read-only, independently frozen stores.

    Digest framing: domain, u64be-length-prefixed table/column/type/key names,
    then R + length-prefixed typed values per ordered row, then E + u64be count.
    Floats use their eight big-endian IEEE-754 bytes, including signed zero.
    result_hash covers the deterministic receipt, excluding itself; no paths,
    wall clocks, transaction IDs or credentials are included. Writer quiescence
    is an operational prerequisite for using these independent snapshots as a
    cutover proof; this command does not fence application writers.
    """
    sys.dont_write_bytecode = True
    receipt = {"schema": "leaf.sessions-exact-parity.v1", "mode": "parity", "scope": "all",
               "encoding": _PARITY_ENCODING, "completed": False, "success": False,
               "exact_equal": False, "result_hash": None, "tables": {}}
    source = None
    deadline = time.monotonic() + _PARITY_DEADLINE_SECONDS
    try:
        _annex_check_deadline(deadline)
        tables = _parity_tables()
        source = sqlite3.connect(sqlite_path.resolve().as_uri() + "?mode=ro", uri=True,
                                timeout=min(5.0, max(0.0, deadline - time.monotonic())))
        source.row_factory = sqlite3.Row
        _annex_source_execute(source, deadline, "PRAGMA query_only = ON")
        _annex_source_execute(source, deadline, "PRAGMA cache_size = -1024")
        _annex_source_execute(source, deadline, "BEGIN")
        with _annex_transaction(_platform_db(), False, deadline) as connection:
            _parity_schema(source, connection, tables, deadline)
            for table, spec in tables.items():
                receipt["tables"][table] = _parity_merge(table, spec,
                    _parity_rows(source, table, spec, deadline, sqlite=True),
                    _parity_rows(connection, table, spec, deadline, sqlite=False), deadline)
        _annex_check_deadline(deadline)
        receipt["completed"] = True
        receipt["exact_equal"] = all(
            not any(e[c] for c in ("missing", "extra", "differing", "invalid")) and
            e["source_count"] == e["target_count"] and e["source_digest"] == e["target_digest"]
            for e in receipt["tables"].values())
        receipt["success"] = receipt["exact_equal"]
        frozen = {k: v for k, v in receipt.items() if k != "result_hash"}
        receipt["result_hash"] = hashlib.sha256(_parity_frame(json.dumps(
            frozen, sort_keys=True, separators=(",", ":")).encode("utf-8"))).hexdigest()
        _annex_check_deadline(deadline)
    except Exception as exc:
        receipt.update(completed=False, success=False, exact_equal=False, result_hash=None)
        receipt["error"] = (str(exc) if isinstance(exc, ParityError) else
                            "parity: deadline exceeded" if isinstance(exc, AnnexError) else
                            "parity: store unreadable or database operation failed")
    finally:
        if source is not None:
            source.close()
    return receipt


class ReverseError(RuntimeError):
    """Fixed, credential-free reverse diagnostics."""


_REVERSE_LINE_BYTES = 1024 * 1024


def _reverse_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _reverse_document(path: Path) -> dict:
    with path.open("rb") as stream:
        content = stream.read(_REVERSE_LINE_BYTES + 1)
    if len(content) > _REVERSE_LINE_BYTES:
        raise ReverseError("reverse: document exceeds buffer budget")
    value = json.loads(content)
    if not isinstance(value, dict):
        raise ReverseError("reverse: expected JSON object")
    return value


def _reverse_fence_state(path: Path) -> tuple:
    # Match platform/mutation_fence.py: 1 admits writers; 0 closes the fence.
    # Unlike runtime fail-closed reads, malformed state is not drain evidence.
    try:
        with path.open("rb") as stream:
            state = stream.read(16)
            stat = os.fstat(stream.fileno())
    except OSError:
        raise ReverseError("reverse: writer fence missing or unreadable") from None
    if state.strip() != b"0" or stat.st_size > 16:
        raise ReverseError("reverse: writer fence must exist and hold 0 (writers stopped)")
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size


def _reverse_fence_lock(lock: Any, *, unlock: bool = False) -> None:
    """Lock the same byte on Windows, or the shared drawing flock on POSIX."""
    if sys.platform == "win32":
        import msvcrt

        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if not unlock and exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise BlockingIOError(exc.errno, "writer fence lock busy") from None
            raise
    else:
        import fcntl

        fcntl.flock(lock.fileno(), fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def _reverse_fence(path: Path | None, deadline: float) -> Iterator[Any]:
    if path is None:
        raise ReverseError("reverse: --fence-file is required; stop all application writers")
    # The exclusive side of the shared drawing mutation lock drains admitted
    # commits and prevents a cooperative controller reopening it until commit.
    initial = _reverse_fence_state(path)
    with Path(str(path) + ".lock").open("a+b") as lock:
        lock_deadline = min(deadline, time.monotonic() + 5)
        while True:
            try:
                _reverse_fence_lock(lock)
                break
            except BlockingIOError:
                if time.monotonic() >= lock_deadline:
                    raise ReverseError("reverse: writer fence lock timeout") from None
                time.sleep(0.01)
        lock_stat = os.fstat(lock.fileno())

        def check() -> None:
            _annex_check_deadline(deadline)
            try:
                current_lock = Path(str(path) + ".lock").stat()
            except OSError:
                raise ReverseError("reverse: writer fence lock lost; transaction rolled back") from None
            if (_reverse_fence_state(path) != initial or
                    (current_lock.st_dev, current_lock.st_ino) != (lock_stat.st_dev, lock_stat.st_ino)):
                raise ReverseError("reverse: writer fence lost; transaction rolled back")

        try:
            check()
            yield check
        finally:
            _reverse_fence_lock(lock, unlock=True)


def _reverse_identities(source: sqlite3.Connection, connection: Any,
                        sqlite_path: Path, tables: Mapping, deadline: float) -> dict:
    identity = _annex_execute(connection, deadline,
        "SELECT current_database() AS database, current_schema() AS schema, "
        "current_user AS username").fetchone()
    postgres = {"host": connection.info.host, "database": identity["database"],
                "schema": identity["schema"], "user": identity["username"]}
    schema = {}
    for spec in tables.values():
        row = _annex_source_execute(source, deadline,
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (spec["source"],)).fetchone()
        # None: a lazily created annex table that was never created (zero rows).
        schema[spec["source"]] = hashlib.sha256(row[0].encode()).hexdigest() if row else None
    stat = sqlite_path.stat()
    return {"postgres": postgres,
            "sqlite": {"path": str(sqlite_path), "device": stat.st_dev,
                       "inode": stat.st_ino, "schema": schema}}


def _reverse_baseline(path: Path | None, identities: Mapping) -> None:
    if path is None:
        raise ReverseError("reverse: --baseline receipt is required")
    receipt = _reverse_document(path)
    if receipt.get("matched") is not True or receipt.get("mismatches") != []:
        raise ReverseError("reverse: baseline is not matched")
    fields = ("deployment", "configuration", "storage", "postgres", "backup", "rpo", "rto")
    observations = receipt.get("observations", {})
    if set(observations) != set(fields):
        raise ReverseError("reverse: invalid baseline observations")
    values = {field: observations[field]["value"] for field in fields}
    for field in fields[:5]:
        _baseline_validate(field, values[field])
    if hashlib.sha256(_reverse_json(values).encode()).hexdigest() != receipt.get("identity_hash"):
        raise ReverseError("reverse: baseline identity hash mismatch")
    target = identities["sqlite"]["path"]
    if (str(Path(values["storage"]["path"]).resolve()) != target or
            str(Path(values["configuration"]["SESSIONS_DB"]["value"]).resolve()) != target or
            any(values["postgres"][k] != v for k, v in identities["postgres"].items())):
        raise ReverseError("reverse: baseline does not match store identities")


def _reverse_metadata(source: sqlite3.Connection, connection: Any,
                      sqlite_path: Path, tables: Mapping, deadline: float) -> dict:
    _parity_schema(source, connection, tables, deadline)
    identities = _reverse_identities(source, connection, sqlite_path, tables, deadline)
    entries = {}
    for table, spec in tables.items():
        entry = _parity_merge(table, spec,
            _parity_rows(source, table, spec, deadline, sqlite=True),
            _parity_rows(connection, table, spec, deadline, sqlite=False), deadline)
        if entry["invalid"]:
            raise ReverseError("reverse: invalid store rows; no mutations allowed")
        entries[table] = {
            "postgres_count": entry["target_count"], "sqlite_count": entry["source_count"],
            "postgres_digest": entry["target_digest"], "sqlite_digest": entry["source_digest"],
            "inserts": entry["extra"], "updates": entry["differing"], "deletes": entry["missing"],
        }
    digests = {}
    for side in ("postgres", "sqlite"):
        digest = hashlib.sha256(b"leaf.reverse.store.v1\x00")
        for table, entry in entries.items():
            digest.update(_parity_frame(table.encode("ascii")))
            digest.update(bytes.fromhex(entry[side + "_digest"]))
            digest.update(struct.pack(">Q", entry[side + "_count"]))
        digests[side + "_digest"] = digest.hexdigest()
    return {"schema": "leaf.sessions-reverse.v1", "mode": "reverse", "scope": "all",
            "encoding": _PARITY_ENCODING, "identities": identities, "tables": entries, **digests}


def _reverse_diff(source: sqlite3.Connection, connection: Any, table: str,
                  spec: Mapping, deadline: float) -> Iterator[dict]:
    left = iter(_parity_rows(source, table, spec, deadline, sqlite=True))
    right = iter(_parity_rows(connection, table, spec, deadline, sqlite=False))
    a, b = next(left, None), next(right, None)
    while a is not None or b is not None:
        _annex_check_deadline(deadline)
        order = (-1 if b is None else 1 if a is None else
                 (_parity_key(spec, a) > _parity_key(spec, b)) -
                 (_parity_key(spec, a) < _parity_key(spec, b)))
        operation = None
        if order < 0:
            operation = {"table": table, "action": "delete",
                         "key": {k: a[k] for k in spec["keys"]}}
            a = next(left, None)
        elif order > 0:
            operation = {"table": table, "action": "insert", "row": b}
            b = next(right, None)
        else:
            if _parity_encode_row(spec, a)[0] != _parity_encode_row(spec, b)[0]:
                operation = {"table": table, "action": "update", "row": b}
            a, b = next(left, None), next(right, None)
        if operation is not None:
            yield operation


def _reverse_operations(source: sqlite3.Connection, connection: Any,
                        tables: Mapping, deadline: float) -> Iterator[dict]:
    # Delete children before parents. Then insert/update parents before children.
    # Annex tables and approvals deliberately have no parent FK.
    for table in reversed(tables):
        for operation in _reverse_diff(source, connection, table, tables[table], deadline):
            if operation["action"] == "delete":
                yield operation
    for table, spec in tables.items():
        for operation in _reverse_diff(source, connection, table, spec, deadline):
            if operation["action"] != "delete":
                yield operation


def _reverse_hasher(metadata: Mapping) -> Any:
    return hashlib.sha256(b"leaf.reverse.plan.v1\x00" +
                          _parity_frame(_reverse_json(metadata).encode("ascii")))


def _reverse_hash_operation(digest: Any, operation: Mapping) -> str:
    encoded = _reverse_json(operation)
    if len(encoded) > _REVERSE_LINE_BYTES - 2:
        raise ReverseError("reverse: oversized plan row")
    digest.update(_parity_frame(encoded.encode("ascii")))
    return encoded


def _reverse_read_plan(path: Path, deadline: float, visit: Any = None) -> tuple[dict, str]:
    """Read our valid JSON envelope one bounded record at a time, never the plan.

    Record delimiters accept LF or CRLF; other whitespace is fixed by this format.
    Hashes cover canonical metadata and every ordered operation, not whitespace.
    """
    with path.open("rb") as stream:
        def line() -> str:
            _annex_check_deadline(deadline)
            result = stream.readline(_REVERSE_LINE_BYTES + 1)
            if not result or len(result) > _REVERSE_LINE_BYTES:
                raise ReverseError("reverse: malformed or oversized plan record")
            if result.endswith(b"\r\n"):
                result = result[:-2] + b"\n"
            return result.decode("ascii")

        first = line()
        suffix = ',"operations":[\n'
        if not first.startswith('{"metadata":') or not first.endswith(suffix):
            raise ReverseError("reverse: malformed plan envelope")
        metadata = json.loads(first[:-len(suffix)] + "}")["metadata"]
        if not isinstance(metadata, dict) or metadata.get("schema") != "leaf.sessions-reverse.v1":
            raise ReverseError("reverse: unsupported plan schema")
        digest = _reverse_hasher(metadata)
        count = 0
        while True:
            record = line()
            if record.startswith('],"plan_hash":'):
                footer = json.loads("{" + record[2:])
                if (set(footer) != {"plan_hash"} or footer["plan_hash"] != digest.hexdigest() or
                        stream.read(1)):
                    raise ReverseError("reverse: plan_hash mismatch")
                return metadata, digest.hexdigest()
            if bool(count) != record.startswith(","):
                raise ReverseError("reverse: malformed operation delimiter")
            operation = json.loads(record[1:] if count else record)
            if not isinstance(operation, dict):
                raise ReverseError("reverse: malformed plan operation")
            _reverse_hash_operation(digest, operation)
            if visit is not None:
                visit(operation)
            count += 1


def _reverse_write_plan(path: Path, metadata: Mapping, operations: Iterator[dict],
                        deadline: float) -> str:
    temporary = None
    try:
        # NamedTemporaryFile uses mode 0600: plans contain private row values.
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent,
                                         prefix=".sessions-reverse-", delete=False) as stream:
            temporary = Path(stream.name)
            header = '{"metadata":' + _reverse_json(metadata) + ',"operations":[\n'
            if len(header) > _REVERSE_LINE_BYTES:
                raise ReverseError("reverse: oversized plan metadata")
            stream.write(header.encode("ascii"))
            digest = _reverse_hasher(metadata)
            for index, operation in enumerate(operations):
                _annex_check_deadline(deadline)
                encoded = _reverse_hash_operation(digest, operation)
                stream.write((("," if index else "") + encoded + "\n").encode("ascii"))
            stream.write(('],"plan_hash":' + json.dumps(digest.hexdigest()) + "}\n").encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        _annex_check_deadline(deadline)
        os.replace(temporary, path)
        temporary = None
        return digest.hexdigest()
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _reverse_mutate(source: sqlite3.Connection, operation: Mapping,
                    tables: Mapping, deadline: float) -> None:
    table, action = operation["table"], operation["action"]
    spec = tables[table]
    row = operation["key"] if action == "delete" else operation["row"]
    predicate = " AND ".join(f"{key} = ?" for key in spec["keys"])
    keys = tuple(row[k] for k in spec["keys"])
    if action == "delete":
        sql, params = f"DELETE FROM {spec['source']} WHERE {predicate}", keys
    elif action == "insert":
        columns = list(spec["columns"])
        sql = f"INSERT INTO {spec['source']} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})"
        params = tuple(row[c] for c in columns)
    elif action == "update":
        columns = [c for c in spec["columns"] if c not in spec["keys"]]
        sql = f"UPDATE {spec['source']} SET " + ",".join(f"{c} = ?" for c in columns) + f" WHERE {predicate}"
        params = tuple(row[c] for c in columns) + keys
    else:
        raise ReverseError("reverse: invalid plan operation")
    if _annex_source_execute(source, deadline, sql, params).rowcount != 1:
        raise ReverseError("reverse: operation affected unexpected row count")


def _reverse_protect_plan(plan: Path, sqlite_path: Path, inputs: Sequence[Path]) -> None:
    protected = [sqlite_path, *(Path(str(sqlite_path) + s) for s in ("-wal", "-shm", "-journal")), *inputs]
    if any(plan.resolve() == p.resolve() or plan.exists() and p.exists() and plan.samefile(p)
           for p in protected):
        raise ReverseError("reverse: plan must not overwrite a store, journal or guard input")


def reconcile_reverse(*, sqlite_path: Path, plan_path: Path, apply: bool = False,
                      baseline_path: Path | None = None, fence_file: Path | None = None,
                      production: bool = False, signed_card: Path | None = None) -> dict:
    """Plan-bound reverse; all SQLite mutations and exact parity precede COMMIT.

    Stores and operations are streamed in one-row keyset batches (<=500).
    The plan is valid JSON with bounded single-line records, so even a plan
    larger than RAM never needs to be loaded as a document.
    """
    sys.dont_write_bytecode = True
    deadline = time.monotonic() + _PARITY_DEADLINE_SECONDS
    source = None
    try:
        sqlite_path = sqlite_path.resolve()
        inputs = [p for p in (baseline_path, fence_file, signed_card) if p is not None]
        if fence_file is not None:
            inputs.append(Path(str(fence_file) + ".lock"))
        _reverse_protect_plan(plan_path, sqlite_path, inputs)
        if production:
            if signed_card is None:
                raise ReverseError("reverse: production requires --signed-card CARD")
            card = _reverse_document(signed_card)
            if any(not isinstance(card.get(k), str) or not card[k].strip() for k in ("card_id", "signature")):
                raise ReverseError("reverse: signed-card requires card_id and signature strings")
        expected_hash = None
        write = False
        if apply:
            planned_metadata, expected_hash = _reverse_read_plan(plan_path, deadline)
            write = any(e[k] for e in planned_metadata["tables"].values()
                        for k in ("inserts", "updates", "deletes"))
        tables = _parity_tables()

        def run(check: Any = None) -> dict:
            nonlocal source
            # Even closing a writable WAL connection can checkpoint existing
            # pages. A zero-change apply must use a genuinely read-only handle.
            source = sqlite3.connect(sqlite_path.as_uri() + ("?mode=rw" if write else "?mode=ro"),
                                     uri=True, timeout=min(5.0, max(0.0, deadline - time.monotonic())))
            source.row_factory = sqlite3.Row
            _annex_source_execute(source, deadline, "PRAGMA foreign_keys = ON")
            _annex_source_execute(source, deadline, "PRAGMA cache_size = -1024")
            _annex_source_execute(source, deadline, "PRAGMA query_only = " + ("OFF" if write else "ON"))
            _annex_source_execute(source, deadline, "BEGIN IMMEDIATE" if write else "BEGIN")
            with _annex_transaction(_platform_db(), False, deadline) as connection:
                metadata = _reverse_metadata(source, connection, sqlite_path, tables, deadline)
                operations = _reverse_operations(source, connection, tables, deadline)
                if not apply:
                    plan_hash = _reverse_write_plan(plan_path, metadata, operations, deadline)
                else:
                    _reverse_baseline(baseline_path, metadata["identities"])
                    digest = _reverse_hasher(metadata)
                    for operation in operations:
                        _reverse_hash_operation(digest, operation)
                    if digest.hexdigest() != expected_hash:
                        raise ReverseError("reverse: stale plan; store identity or digest changed")
                    check()
                    _, applied_hash = _reverse_read_plan(plan_path, deadline,
                        lambda op: _reverse_mutate(source, op, tables, deadline))
                    if applied_hash != expected_hash:
                        raise ReverseError("reverse: plan changed during apply")
                    # Pair 3's comparison runs against this UNCOMMITTED SQLite
                    # view and the same PG snapshot used to bind the plan.
                    for table, spec in tables.items():
                        entry = _parity_merge(table, spec,
                            _parity_rows(source, table, spec, deadline, sqlite=True),
                            _parity_rows(connection, table, spec, deadline, sqlite=False), deadline)
                        if (any(entry[k] for k in ("missing", "extra", "differing", "invalid")) or
                                entry["source_digest"] != entry["target_digest"]):
                            raise ReverseError("reverse: exact parity failed; transaction rolled back")
                    plan_hash = expected_hash
            # Exit the PG snapshot first: its cleanup/deadline failures must
            # still roll back SQLite. Keep the writer fence locked throughout.
            if apply:
                stat = sqlite_path.stat()
                identity = metadata["identities"]["sqlite"]
                if (stat.st_dev, stat.st_ino) != (identity["device"], identity["inode"]):
                    raise ReverseError("reverse: target identity changed; transaction rolled back")
                check()
                _annex_source_execute(source, deadline, "COMMIT" if write else "ROLLBACK")
            return {"mode": "reverse", "scope": "all", "success": True, "applied": apply,
                    "plan_hash": plan_hash, "tables": metadata["tables"],
                    "changes": sum(e[k] for e in metadata["tables"].values()
                                   for k in ("inserts", "updates", "deletes"))}

        if apply:
            with _reverse_fence(fence_file, deadline) as check:
                return run(check)
        return run()
    except Exception as exc:
        if isinstance(exc, ReverseError):
            raise
        if isinstance(exc, ParityError):
            raise ReverseError("reverse: " + str(exc)) from None
        if isinstance(exc, AnnexError):
            raise ReverseError("reverse: deadline exceeded; transaction rolled back") from None
        if isinstance(exc, BaselineError):
            raise ReverseError("reverse: baseline validation failed") from None
        raise ReverseError("reverse: store, plan or guard unavailable; transaction rolled back") from None
    finally:
        if source is not None:
            # close() rolls back on EVERY pre-commit exception, including fault
            # injection, timeouts, invalid parity, and lost fences.
            source.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("backfill", "parity", "baseline", "reverse"), required=True)
    parser.add_argument("--scope", choices=("sessions", "annex", "all"), default="sessions")
    parser.add_argument("--require-exact", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--production", action="store_true")
    parser.add_argument("--signed-card", type=Path)
    parser.add_argument("--approval", help="production annex backfill: the rail's approval id")
    parser.add_argument("--refresh", action="store_true",
                        help="production annex backfill: replace both target tables from the source")
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--fence-file", type=Path)
    parser.add_argument("--expected", type=Path)
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--cluster", default=os.environ.get("LEAF_ECS_CLUSTER"))
    parser.add_argument("--service", default=os.environ.get("LEAF_ECS_SERVICE", "leaf-platform"))
    parser.add_argument("--container", default=os.environ.get("LEAF_ECS_CONTAINER", "app"))
    parser.add_argument("--region", default=os.environ.get("AWS_REGION"))
    parser.add_argument(
        "--sqlite",
        type=Path,
        default=None,
        help="legacy SQLite path; defaults to the app's own SESSIONS_DB resolution",
    )
    parser.add_argument(
        "--allow-empty-source",
        action="store_true",
        help=(
            "accept a clean exit when the legacy source holds no rows at all and"
            " the target holds some. Withheld by default because that is the"
            " shape a DESTROYED source takes, and it reconciles trivially"
        ),
    )
    args = parser.parse_args(argv)
    annex_backfill = args.mode == "backfill" and args.scope == "annex"
    if (args.approval is not None or args.refresh) and not (annex_backfill and args.production):
        print("annex: --approval and --refresh are only valid with --mode backfill --scope annex"
              " --production", file=sys.stderr)
        return 2
    if args.production and args.mode in ("parity", "baseline"):
        print(f"{args.mode}: --production is not accepted; this mode is read-only", file=sys.stderr)
        return 2
    if args.mode == "reverse":
        try:
            if args.scope != "all" or args.plan is None:
                raise ReverseError("reverse: use --mode reverse --scope all --plan PATH [--apply]")
            sqlite_path = args.sqlite if args.sqlite is not None else Path(
                os.environ.get("SESSIONS_DB", str(ROOT / "server" / "sessions.db")))
            receipt = reconcile_reverse(sqlite_path=sqlite_path, plan_path=args.plan, apply=args.apply,
                baseline_path=args.baseline, fence_file=args.fence_file,
                production=args.production, signed_card=args.signed_card)
            print(_reverse_json(receipt))
            return 0
        except Exception as exc:
            print(str(exc) if isinstance(exc, ReverseError) else
                  "reverse: operation failed; transaction rolled back", file=sys.stderr)
            return 2
    if args.scope == "all" or args.require_exact:
        try:
            if args.scope != "all" or args.mode != "parity" or args.apply:
                raise ParityError("parity: use --mode parity --scope all [--require-exact] without --apply")
            sqlite_path = args.sqlite if args.sqlite is not None else Path(
                os.environ.get("SESSIONS_DB", str(ROOT / "server" / "sessions.db")))
            output = args.receipt or Path("sessions-parity-receipt.json")
            source_path = sqlite_path.resolve()
            protected = (source_path, Path(str(source_path) + "-wal"),
                         Path(str(source_path) + "-shm"), Path(str(source_path) + "-journal"))
            if any(output.resolve() == path or output.exists() and path.exists() and output.samefile(path)
                   for path in protected):
                raise ParityError("parity: receipt must not overwrite SQLite or its journal")
            with output.open("w", encoding="utf-8") as receipt_output:
                receipt = reconcile_parity(sqlite_path=sqlite_path)
                rendered = json.dumps(receipt, sort_keys=True, separators=(",", ":"))
                print(rendered)
                receipt_output.write(rendered + "\n")
            return 0 if receipt["success"] else 1 if receipt["completed"] else 2
        except Exception as exc:
            print(str(exc) if isinstance(exc, ParityError) else
                  "parity: receipt unavailable", file=sys.stderr)
            return 2
    if args.mode == "baseline":
        try:
            # Database helpers are imported lazily; baseline must not create
            # Python bytecode files as an incidental effect of those imports.
            sys.dont_write_bytecode = True
            if not args.receipt or not args.cluster:
                raise BaselineError("baseline: --receipt and --cluster are required")
            if args.expected and args.expected.resolve() == args.receipt.resolve():
                raise BaselineError("baseline: receipt must not overwrite expected")
            expected = json.loads(args.expected.read_text(encoding="utf-8")) if args.expected else None
            receipt = baseline(provider=LiveBaselineProvider(
                cluster=args.cluster, service=args.service, container=args.container,
                region=args.region), expected=expected)
            args.receipt.write_text(json.dumps(receipt, sort_keys=True, indent=2) + "\n", encoding="utf-8")
            for field in receipt["mismatches"]:
                print(f"baseline mismatch: {field}", file=sys.stderr)
            return 0 if receipt["matched"] else 1
        except Exception as exc:
            print(str(exc) if isinstance(exc, BaselineError) else
                  "baseline: observation or receipt unavailable", file=sys.stderr)
            return 2
    if args.production and args.scope != "annex":
        # Flags alone never authorize production; refuse before opening either
        # store or a receipt. Only the annex backfill has a production fence.
        print("sessions: --production is implemented only for --mode backfill --scope annex",
              file=sys.stderr)
        return 2
    if args.scope == "annex":
        try:
            if args.mode != "backfill":
                raise AnnexError("annex: only --mode backfill is implemented")
            if args.production and args.signed_card is not None:
                raise AnnexError("annex: production takes --approval ID, not --signed-card")
            sqlite_path = args.sqlite if args.sqlite is not None else Path(
                os.environ.get("SESSIONS_DB", str(ROOT / "server" / "sessions.db")))
            if args.production:
                # Every production refusal happens before a store or receipt opens.
                _annex_production_guard(sqlite_path, args.apply, args.approval)
            if args.receipt is not None and str(args.receipt) == "-":
                # Stdout only: the one-shot rail's container has no writable volume.
                receipt = reconcile_annex(sqlite_path=sqlite_path, apply=args.apply,
                                          production=args.production, approval=args.approval,
                                          refresh=args.refresh)
                print(json.dumps(receipt, sort_keys=True, separators=(",", ":")))
                return 0 if receipt["success"] else 2
            output = args.receipt or Path("annex-backfill-receipt.json")
            source_path = sqlite_path.resolve()
            if (output.resolve() in {source_path, Path(str(source_path) + "-wal"),
                                     Path(str(source_path) + "-shm"), Path(str(source_path) + "-journal")} or
                    (output.exists() and sqlite_path.exists() and output.samefile(sqlite_path))):
                raise AnnexError("annex: receipt must not overwrite SQLite or its journal")
            # Probe the destination before mutation, but preserve any previous
            # receipt until a complete successful replacement is ready.
            if output.is_dir():
                raise OSError("receipt destination is a directory")
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                        dir=output.parent, prefix=".annex-receipt-", delete=False) as receipt_output:
                    temporary = Path(receipt_output.name)
                    receipt = reconcile_annex(sqlite_path=sqlite_path, apply=args.apply,
                                              production=args.production, approval=args.approval,
                                              refresh=args.refresh)
                    rendered = json.dumps(receipt, sort_keys=True, separators=(",", ":"))
                    print(rendered)
                    receipt_output.write(rendered + "\n")
                    receipt_output.flush()
                    os.fsync(receipt_output.fileno())
                if receipt["success"] or not output.exists():
                    os.replace(temporary, output)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            return 0 if receipt["success"] else 2
        except Exception as exc:
            print(str(exc) if isinstance(exc, AnnexError) else
                  "annex: receipt unavailable", file=sys.stderr)
            return 2
    try:
        sqlite_path = args.sqlite if args.sqlite is not None else default_sqlite_path()
        receipt = reconcile(sqlite_path=sqlite_path, mode=args.mode, apply=args.apply)
    except Exception as exc:  # noqa: BLE001
        # Deliberately broad. Exit 1 means "ran to completion, parity failed"
        # and a caller gates a data-authority flip on that distinction, so a
        # driver error must NOT surface as 1. psycopg's exceptions derive from
        # Exception and not from any of OSError/RuntimeError/sqlite3.Error, so
        # a narrow clause let a connection failure exit 1 with a traceback.
        print(f"sessions authority reconciliation failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(receipt, sort_keys=True, separators=(",", ":")))
    if not receipt["reconciled"]:
        if not receipt["source_stable"]:
            print(
                "sessions authority source changed during the run; re-run",
                file=sys.stderr,
            )
        else:
            print("sessions authority parity failed", file=sys.stderr)
        return 1
    if receipt["empty_source_populated_target"] and not args.allow_empty_source:
        print(
            "sessions authority source holds no rows while the target holds"
            f" {sum(receipt['target_counts'].values())}. That reconciles"
            " trivially and proves only that an empty set is a subset; it is NOT"
            " a cutover receipt. If the source is legitimately empty (for"
            " example a task-local store that a deploy just replaced), re-run"
            " with --allow-empty-source and record why.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
