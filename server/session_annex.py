"""Shared store-mode plumbing for the per-session annex tables.

`server/checkpoints.py` and `server/session_policy.py` each own one table that
0012 never gave a PostgreSQL home. They share a selector, a mode vocabulary, a
PostgreSQL loader and a shadow comparator; only their queries differ. Those
shared parts live here so the two cannot drift apart, and so a third annex table
inherits them for free.

WHY ITS OWN SELECTOR, AND NOT `LEAF_SESSIONS_STORE`. Both were arguable and the
tradeoff is recorded in docs/POSTGRES-CUTOVER.md.

RETRACTED, because it was the reason first given here and it is FALSE: that
reuse would retroactively fail `assert_schema_current()` for staging's current
mode while a separate selector would not. Selector-scoped requirements cover
columns and catalog contracts only. `migration_manifest()` globs EVERY shipped
`.sql`, and `schema_status()` fails on any `missing_migrations` entry with no
reference to a selector, so adding 0029 moves the readiness verdict for every
PostgreSQL-connected deployment until it is applied, whatever this selector is
named. Caught in review round 1. The real consequence is a deploy-ORDERING one
and belongs in the doc, not in a selector argument.

The reasons that survive:

1. The two authorities have DIFFERENT PREREQUISITES, and coupling would hide
   that. Sessions has a backfill command and a parity command. This annex has
   a dry-run-first backfill, but still lacks parity and a reverse writer. On one
   selector, flipping sessions would silently move an authority whose
   prerequisites are unmet, because there would be no second decision to make.
   A separate selector forces that decision to be taken explicitly and refused
   where it is not ready.
2. ROLLBACK ASYMMETRY. The sessions rollback path is `postgres` -> `shadow` ->
   `legacy`. This annex cannot follow it: nothing writes PostgreSQL back to
   SQLite, and on staging the legacy target is an empty task-local file. Shared,
   a sessions rollback would drag the annex into an unreadable state with no
   separate decision point.
3. A SELECTOR CANNOT HAVE TWO OWNERS. Review round 2 caught this stated
   backwards. The rule the inventory contract enforces is one AUTHORITY per
   selector ("selector ... is owned more than once"), NOT one selector per
   authority: an authority may own several, and two of the seventeen do, which
   is why the repository carries nineteen selectors. Sharing
   `LEAF_SESSIONS_STORE` would give one selector two owning authorities, which
   the contract rejects outright.

The harmful COMBINATION that sharing a selector would have made unrepresentable
is `sessions=postgres` with `annex=legacy` -- a session that outlives its own
checkpoints, which is the user-visible regression this module exists to prevent.
That is instead declared in `platform/authority-inventory.json` as a selector
dependency, the same mechanism LEAF_UPLOAD_STORE -> LEAF_DRAWING_STORE already
uses, so it is checked at review time rather than in a live request.

MODES, and what `shadow` does NOT do. The vocabulary matches session_store's
five deliberately: production keeps these tables on durable EFS SQLite with real
rows, so its cutover needs dual-write and shadow parity, and a shared vocabulary
keeps a coupled flip readable. Following session_store's own rule, `shadow`
compares READS only. `append_event` performs no post-write comparison there, and
neither do `create_checkpoint` or `set_policy`: in `shadow` mode PostgreSQL is
by definition not receiving the write, so comparing straight after one tests a
target you deliberately did not update.

DUPLICATED LOADER, on purpose. `platform_db()` repeats
`session_store._platform_db`. Reaching into that module to save fifteen lines
would put an import edge on the highest-blast file in this area while its own
flip is mid-flight on staging. Both copies populate the SAME
`sys.modules["leaf_platform"]` entry, so they share one loaded package at
runtime and can only disagree about how it is first created.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from typing import Any, NamedTuple

SERVER_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = SERVER_DIR.parent

SELECTOR = "LEAF_SESSION_ANNEX_STORE"

STORE_MODES = {
    "legacy", "dual_write", "dual_write_shadow", "shadow", "postgres",
}
DUAL_WRITE_MODES = {"dual_write", "dual_write_shadow"}
SHADOW_READ_MODES = {"shadow", "dual_write_shadow"}

PG_CHECKPOINTS_TABLE = "app_session_checkpoints"
PG_POLICIES_TABLE = "app_session_policies"


class AnnexColumn(NamedTuple):
    name: str
    pg_type: str
    required: bool
    constraint_note: str


class AnnexManifest(NamedTuple):
    source_table: str
    target_table: str
    primary_key: str
    column_constraints: tuple[AnnexColumn, ...]

    @property
    def columns(self) -> tuple[str, ...]:
        return tuple(column.name for column in self.column_constraints)


# Immutable migration contract, in INSERT/canonical-digest order. These are
# deliberately independent of runtime getters (which omit/default values).
CHECKPOINTS_MANIFEST = AnnexManifest(
    "session_checkpoints", PG_CHECKPOINTS_TABLE, "checkpoint_id", (
        AnnexColumn("checkpoint_id", "text", True, "sole primary key"),
        AnnexColumn("session_id", "text", True, "no parent foreign key"),
        AnnexColumn("tenant_id", "text", True, "not part of primary key"),
        AnnexColumn("drawing_id", "text", False, "nullable, unchanged text"),
        AnnexColumn("drawing_version", "text", False, "nullable text, not numeric"),
        AnnexColumn("transcript_seq", "bigint", True, "integer >= 0; never default NULL"),
        AnnexColumn("label", "text", False, "nullable, unchanged text"),
        AnnexColumn("created_at", "double precision", True, "finite binary64, exact"),
    ),
)
POLICIES_MANIFEST = AnnexManifest(
    "session_policies", PG_POLICIES_TABLE, "session_id", (
        AnnexColumn("session_id", "text", True, "sole primary key; no parent foreign key"),
        AnnexColumn("tenant_id", "text", True, "not part of primary key"),
        AnnexColumn("policy", "text", True, "confirm_all | auto_approve_reads | plan_first | studio_direct"),
        AnnexColumn("updated_at", "double precision", False, "nullable finite binary64, exact"),
    ),
)
ANNEX_MANIFESTS = (CHECKPOINTS_MANIFEST, POLICIES_MANIFEST)


def store_mode() -> str:
    """Return the call-time annex authority mode, rejecting unsafe typos.

    Read per call rather than at import, so a test or an operator can change it
    without reloading the module. ``legacy`` uses SQLite only. ``dual_write``
    mirrors writes while reads stay on SQLite. ``dual_write_shadow`` also
    compares reads. ``shadow`` compares reads but never writes PostgreSQL.
    ``postgres`` is PostgreSQL authority.
    """
    value = os.environ.get(SELECTOR, "legacy").strip().lower()
    if value not in STORE_MODES:
        supported = ", ".join(sorted(STORE_MODES))
        raise RuntimeError(
            f"invalid {SELECTOR} {value!r}; expected one of: {supported}"
        )
    return value


def platform_db():
    """Load the local platform database package without shadowing stdlib platform."""
    loaded = sys.modules.get("leaf_platform")
    if loaded is None:
        pkg_dir = _PROJECT_ROOT / "platform"
        spec = importlib.util.spec_from_file_location(
            "leaf_platform", pkg_dir / "__init__.py",
            submodule_search_locations=[str(pkg_dir)],
        )
        if spec is None or spec.loader is None:
            raise RuntimeError("could not load the Leaf platform database package")
        loaded = importlib.util.module_from_spec(spec)
        sys.modules["leaf_platform"] = loaded
        spec.loader.exec_module(loaded)
    from leaf_platform import db
    return db


def shadow_equal(label: str, legacy: Any, postgres: Any) -> None:
    """Fail closed when a shadow read disagrees with the legacy authority."""
    if legacy != postgres:
        raise RuntimeError(f"{label} shadow mismatch")


def ensure_started() -> None:
    """Refuse to mirror into a schema that is not there.

    Same bound as ``session_store._pg_ensure_started``: this is presence, not
    currency. It does not check migration history, columns, constraints or
    indexes -- ``platform.db.assert_schema_current()`` is what does that, and it
    is what a deploy pre-flight should run.
    """
    db = platform_db()
    with db.cursor() as cur:
        cur.execute(
            f"SELECT to_regclass('{PG_CHECKPOINTS_TABLE}') AS checkpoints,"
            f" to_regclass('{PG_POLICIES_TABLE}') AS policies"
        )
        row = cur.fetchone()
    if not row or not all(row.values()):
        raise RuntimeError(
            "PostgreSQL session annex schema is unavailable;"
            " apply 0029_session_annex.sql"
        )
