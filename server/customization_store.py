"""SQLite repository for durable Leaf customization coordination.

Each operation opens a SQLite connection and uses a database transaction for
correctness.  In-process locks are deliberately not part of this design, so
multiple workers and processes contend through SQLite's transactional CAS.
"""
from __future__ import annotations

import hmac
import hashlib
import json
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Sequence
from uuid import uuid4

from customization_audit import audit_payload, event_from_row
from tool_record_fields import (
    ToolRecordFieldError,
    canonicalize_catalog_record_fields,
    parse_catalog_record_fields_json,
    validate_graph_input,
)
from customization_models import (
    AuditEvent,
    ChangeSet,
    ChangeSetConflictError,
    ChangeSetNotFoundError,
    ChangeState,
    StageAttemptFailure,
    EffectiveCatalog,
    IdempotencyReplayError,
    InvalidTransitionError,
    RetryTargetInvalidError,
    TERMINAL_STATES,
    require_bounded,
    require_nonempty,
    require_sha,
    require_uuid,
)


NAMED_CREATE_PREFIX = "named-create:"

# A synchronous stage() call owns its STAGING row for the whole harness call
# under a lease whose owner carries this prefix. No worker_id() can produce it
# (a hostname never contains "/"), so the worker can tell an abandoned
# synchronous stage from an expired worker lease and never re-runs one outside
# the turn (and turn budget) that admitted it.
SYNC_STAGE_OWNER_PREFIX = "sync-stage/"
SYNC_STAGE_ABANDONED = "stage_sync_abandoned"
# Inlined as SQL literals (no bind parameters: PostgreSQL cannot type a bare
# parameter inside substr()/CASE); both are fixed module constants.
_SYNC_OWNER_SQL = (
    f"substr(stage_lease_owner, 1, {len(SYNC_STAGE_OWNER_PREFIX)}) = '{SYNC_STAGE_OWNER_PREFIX}'"
)

_SYNC_OWNER_CLAIMED = f"stage_lease_owner IS NOT NULL AND {_SYNC_OWNER_SQL}"
_ABANDONED_SYNC_BATCH = 50


def is_sync_stage_owner(owner: Any) -> bool:
    return isinstance(owner, str) and owner.startswith(SYNC_STAGE_OWNER_PREFIX)
_STATE_SQL = ", ".join(repr(state.value) for state in ChangeState)
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS customization_change_sets (
  change_set_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ({_STATE_SQL})),
  version INTEGER NOT NULL CHECK (version >= 0),
  base_commit TEXT NOT NULL,
  staged_commit TEXT,
  catalog_digest TEXT,
  desired_platform_release TEXT NOT NULL,
  workspace_contract_digest TEXT NOT NULL,
  author_subject TEXT NOT NULL,
  approver_subject TEXT,
  change_kind TEXT NOT NULL DEFAULT 'create' CHECK (change_kind IN ('create', 'revise')),
  target_tool_name TEXT,
  plan_json TEXT,
  plan_digest TEXT,
  plan_confirmation_id TEXT,
  compile_summary_json TEXT,
  request_description TEXT,
  request_fingerprint TEXT,
  authority_session_id TEXT,
  authority_turn_id TEXT,
  request_graph_input TEXT,
  base_catalog_change_set_id TEXT,
  catalog_record_fields_json TEXT,
  tool_target TEXT,
  stage_attempt INTEGER NOT NULL DEFAULT 0,
  stage_lease_owner TEXT,
  stage_lease_expires_at INTEGER,
  stage_heartbeat_at INTEGER,
  stage_next_attempt_at INTEGER NOT NULL DEFAULT 0,
  stage_error_code TEXT,
  stage_error_message TEXT,
  stage_error_retryable INTEGER NOT NULL DEFAULT 0 CHECK (stage_error_retryable IN (0, 1)),
  stage_phase TEXT NOT NULL DEFAULT 'queued',
  stage_started_at TEXT,
  stage_finished_at TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  UNIQUE (tenant_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS effective_catalogs (
  tenant_id TEXT PRIMARY KEY,
  change_set_id TEXT NOT NULL,
  catalog_commit TEXT NOT NULL,
  catalog_digest TEXT NOT NULL,
  effective_platform_release TEXT NOT NULL,
  workspace_contract_digest TEXT NOT NULL,
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  FOREIGN KEY (change_set_id) REFERENCES customization_change_sets(change_set_id)
);

CREATE TABLE IF NOT EXISTS customization_audit_events (
  event_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  change_set_id TEXT NOT NULL,
  prior_state TEXT CHECK (prior_state IN ({_STATE_SQL}) OR prior_state IS NULL),
  next_state TEXT NOT NULL CHECK (next_state IN ({_STATE_SQL})),
  author_subject TEXT,
  approver_subject TEXT,
  base_commit TEXT,
  staged_commit TEXT,
  catalog_digest TEXT,
  platform_release TEXT,
  workspace_contract_digest TEXT,
  idempotency_key TEXT NOT NULL,
  result TEXT NOT NULL CHECK (result IN ('ok', 'denied', 'failed')),
  reason_code TEXT,
  payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  FOREIGN KEY (change_set_id) REFERENCES customization_change_sets(change_set_id),
  UNIQUE (tenant_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS customization_recovery_idx
  ON customization_change_sets (state, tenant_id);

CREATE TABLE IF NOT EXISTS customization_stage_attempt_history (
  tenant_id TEXT NOT NULL,
  change_set_id TEXT NOT NULL REFERENCES customization_change_sets(change_set_id),
  failed_version INTEGER NOT NULL,
  attempt INTEGER NOT NULL,
  reason_code TEXT,
  reason_message TEXT,
  retryable INTEGER NOT NULL CHECK (retryable IN (0, 1)),
  authority_session_id TEXT,
  authority_turn_id TEXT,
  finished_at TEXT,
  retry_authority_session_id TEXT NOT NULL,
  retry_authority_turn_id TEXT NOT NULL,
  PRIMARY KEY (tenant_id, change_set_id, failed_version, attempt)
);

CREATE TABLE IF NOT EXISTS customization_stage_grants (
  change_set_id TEXT PRIMARY KEY REFERENCES customization_change_sets(change_set_id),
  tenant_id TEXT NOT NULL,
  author_subject TEXT NOT NULL,
  tier TEXT NOT NULL,
  binding_digest TEXT NOT NULL,
  authority_session_id TEXT NOT NULL,
  authority_turn_id TEXT NOT NULL,
  issued_ms BIGINT NOT NULL,
  expires_ms BIGINT NOT NULL,
  dispatches INTEGER NOT NULL DEFAULT 0 CHECK (dispatches BETWEEN 0 AND 2),
  last_attempt INTEGER NOT NULL DEFAULT 0,
  revoked_ms BIGINT,
  revoked_reason TEXT,
  CHECK (expires_ms > issued_ms)
);

CREATE TABLE IF NOT EXISTS customization_confirmations (
  confirmation_id TEXT PRIMARY KEY,
  tenant_id TEXT,
  change_set_id TEXT,
  payload_json TEXT NOT NULL,
  signature TEXT NOT NULL,
  consumed INTEGER NOT NULL DEFAULT 0 CHECK (consumed IN (0, 1)),
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS customization_publication_requests (
  tenant_id TEXT NOT NULL,
  change_set_id TEXT NOT NULL,
  confirmation_id TEXT,
  status TEXT NOT NULL DEFAULT 'awaiting_approval',
  reason_code TEXT,
  review_details_json TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  PRIMARY KEY (tenant_id, change_set_id),
  FOREIGN KEY (change_set_id) REFERENCES customization_change_sets(change_set_id),
  FOREIGN KEY (confirmation_id) REFERENCES customization_confirmations(confirmation_id)
);

CREATE TABLE IF NOT EXISTS customization_review_decisions (
  tenant_id TEXT NOT NULL,
  change_set_id TEXT NOT NULL,
  staged_commit TEXT NOT NULL CHECK (length(staged_commit) = 40),
  catalog_digest TEXT NOT NULL,
  decision TEXT NOT NULL CHECK (decision IN ('approve', 'request_changes')),
  approval_kind TEXT NOT NULL CHECK (approval_kind IN ('self', 'independent')),
  approver_subject TEXT NOT NULL,
  approver_role TEXT NOT NULL CHECK (approver_role IN ('owner', 'reviewer')),
  comment TEXT CHECK (length(comment) <= 500),
  confirmation_id TEXT,
  decided_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  PRIMARY KEY (tenant_id, change_set_id, staged_commit)
);
CREATE TRIGGER IF NOT EXISTS customization_review_no_update
  BEFORE UPDATE ON customization_review_decisions BEGIN
    SELECT RAISE(ABORT, 'Customization review decisions are immutable');
  END;
CREATE TRIGGER IF NOT EXISTS customization_review_no_delete
  BEFORE DELETE ON customization_review_decisions BEGIN
    SELECT RAISE(ABORT, 'Customization review decisions are immutable');
  END;

CREATE TABLE IF NOT EXISTS customization_removal_requests (
  tenant_id TEXT NOT NULL,
  change_set_id TEXT NOT NULL,
  target_tool_name TEXT NOT NULL,
  expected_catalog_digest TEXT NOT NULL,
  predecessor_change_set_id TEXT NOT NULL,
  predecessor_catalog_commit TEXT NOT NULL,
  predecessor_catalog_digest TEXT NOT NULL,
  predecessor_platform_release TEXT NOT NULL,
  predecessor_workspace_contract_digest TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  PRIMARY KEY (tenant_id, change_set_id),
  FOREIGN KEY (change_set_id) REFERENCES customization_change_sets(change_set_id)
);

CREATE TABLE IF NOT EXISTS customization_deployment_snapshots (
  snapshot_id TEXT PRIMARY KEY,
  payload_json TEXT NOT NULL,
  effective_catalog_digest TEXT NOT NULL,
  platform_release TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  UNIQUE (idempotency_key)
);

CREATE TABLE IF NOT EXISTS customization_deployment_audit (
  audit_id TEXT PRIMARY KEY,
  snapshot_id TEXT NOT NULL,
  action TEXT NOT NULL CHECK (action IN ('snapshot', 'verify', 'restore', 'restore_verify')),
  result TEXT NOT NULL CHECK (result IN ('ok', 'failed')),
  idempotency_key TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  FOREIGN KEY (snapshot_id) REFERENCES customization_deployment_snapshots(snapshot_id)
);
"""

_MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,127}")


def clean_model_id(value: Any) -> Optional[str]:
    """Validate and bound a harness-reported authoring model identifier."""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped or not _MODEL_ID_RE.fullmatch(stripped):
        return None
    return stripped


_NEXT = {
    ChangeState.CREATED: {ChangeState.STAGING},
    ChangeState.STAGING: {ChangeState.STAGED},
    ChangeState.STAGED: {ChangeState.AWAITING_APPROVAL},
    ChangeState.AWAITING_APPROVAL: {ChangeState.APPROVED},
    ChangeState.APPROVED: {ChangeState.PUBLISHING},
    # A publish the harness refused for good (lost CAS, remote did not accept)
    # ends SUPERSEDED so it releases the tenant's single PUBLISHING slot.
    ChangeState.PUBLISHING: {ChangeState.PUBLISHED, ChangeState.SUPERSEDED},
    ChangeState.PUBLISHED: {ChangeState.ROLLED_BACK},
}


class CustomizationRepository:
    """Storage-independent interface implemented by ``SQLiteCustomizationStore``."""

    def create_change_set(self, **kwargs: object) -> ChangeSet:
        raise NotImplementedError

    def transition(self, **kwargs: object) -> ChangeSet:
        raise NotImplementedError

    def publish(self, **kwargs: object) -> EffectiveCatalog:
        raise NotImplementedError

    def publish_branch(self, **kwargs: object) -> ChangeSet:
        raise NotImplementedError

    def list_published_branch_change_sets(
        self, *, tenant_id: str, tool_name: Optional[str] = None, limit: int = 200, target: str = "branch",
    ) -> list[ChangeSet]:
        raise NotImplementedError

    def record_ui_save_staged(self, **kwargs: object) -> tuple[ChangeSet, bool]:
        raise NotImplementedError


class SQLiteCustomizationStore(CustomizationRepository):
    def __init__(self, database_path: str | Path) -> None:
        self.database_path = str(database_path)
        self._initialize_lock = threading.Lock()
        self._initialized = False

    def initialize(self) -> None:
        """Create and migrate the schema once for this store instance."""
        if self._initialized:
            return
        with self._initialize_lock:
            if self._initialized:
                return
            if self.database_path != ":memory:":
                Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
            with self._connection() as conn:
                conn.executescript(_SCHEMA)
                conn.execute("BEGIN IMMEDIATE")
                try:
                    self._migrate_confirmation_bindings(conn)
                    self._migrate_publication_requests(conn)
                    self._migrate_change_bindings(conn)
                    self._migrate_stage_jobs(conn)
                    self._migrate_record_fields(conn)
                except Exception:
                    conn.rollback()
                    raise
                else:
                    conn.commit()
            self._initialized = True

    @staticmethod
    def _migrate_confirmation_bindings(conn: sqlite3.Connection) -> None:
        """Add indexed bindings and backfill confirmations from older schemas."""
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(customization_confirmations)")
        }
        for column in ("tenant_id", "change_set_id"):
            if column not in columns:
                conn.execute(
                    f"ALTER TABLE customization_confirmations ADD COLUMN {column} TEXT"
                )

        legacy_rows = conn.execute(
            "SELECT confirmation_id, payload_json FROM customization_confirmations "
            "WHERE tenant_id IS NULL OR change_set_id IS NULL"
        ).fetchall()
        for row in legacy_rows:
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, json.JSONDecodeError):
                continue
            tenant_id = payload.get("tenant_id")
            change_set_id = payload.get("change_set_id")
            if not isinstance(tenant_id, str) or not isinstance(change_set_id, str):
                continue
            conn.execute(
                "UPDATE customization_confirmations "
                "SET tenant_id = ?, change_set_id = ? WHERE confirmation_id = ?",
                (tenant_id, change_set_id, row["confirmation_id"]),
            )

        conn.execute(
            "CREATE INDEX IF NOT EXISTS customization_confirmation_lookup_idx "
            "ON customization_confirmations "
            "(tenant_id, change_set_id, consumed, created_at DESC)"
        )

    @staticmethod
    def _migrate_publication_requests(conn: sqlite3.Connection) -> None:
        """Add request status without changing the staged change state."""
        columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(customization_publication_requests)"
            )
        }
        if "status" not in columns:
            conn.execute(
                "ALTER TABLE customization_publication_requests "
                "ADD COLUMN status TEXT NOT NULL DEFAULT 'awaiting_approval'"
            )
        if "reason_code" not in columns:
            conn.execute(
                "ALTER TABLE customization_publication_requests "
                "ADD COLUMN reason_code TEXT"
            )
        if "review_details_json" not in columns:
            conn.execute("ALTER TABLE customization_publication_requests ADD COLUMN review_details_json TEXT")

    @staticmethod
    def _migrate_change_bindings(conn: sqlite3.Connection) -> None:
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(customization_change_sets)")
        }
        if "change_kind" not in columns:
            conn.execute(
                "ALTER TABLE customization_change_sets ADD COLUMN "
                "change_kind TEXT NOT NULL DEFAULT 'create'"
            )
        if "target_tool_name" not in columns:
            conn.execute(
                "ALTER TABLE customization_change_sets ADD COLUMN target_tool_name TEXT"
            )
        if "tool_target" not in columns:
            conn.execute(
                "ALTER TABLE customization_change_sets ADD COLUMN tool_target TEXT"
            )

    @staticmethod
    def _migrate_stage_jobs(conn: sqlite3.Connection) -> None:
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(customization_change_sets)")
        }
        definitions = {
            "request_description": "TEXT",
            "plan_json": "TEXT",
            "plan_digest": "TEXT",
            "plan_confirmation_id": "TEXT",
            "compile_summary_json": "TEXT",
            "request_fingerprint": "TEXT",
            "authority_session_id": "TEXT",
            "authority_turn_id": "TEXT",
            "stage_attempt": "INTEGER NOT NULL DEFAULT 0",
            "stage_lease_owner": "TEXT",
            "stage_lease_expires_at": "INTEGER",
            "stage_heartbeat_at": "INTEGER",
            "stage_next_attempt_at": "INTEGER NOT NULL DEFAULT 0",
            "stage_error_code": "TEXT",
            "stage_error_message": "TEXT",
            "stage_error_retryable": "INTEGER NOT NULL DEFAULT 0",
            "stage_phase": "TEXT NOT NULL DEFAULT 'queued'",
            "stage_started_at": "TEXT",
            "stage_finished_at": "TEXT",
        }
        for name, definition in definitions.items():
            if name not in columns:
                conn.execute(
                    f"ALTER TABLE customization_change_sets ADD COLUMN {name} {definition}"
                )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS customization_change_sets_plan_idx "
            "ON customization_change_sets (tenant_id, plan_confirmation_id) "
            "WHERE plan_confirmation_id IS NOT NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS customization_stage_claim_idx "
            "ON customization_change_sets "
            "(state, stage_next_attempt_at, stage_lease_expires_at)"
        )

    @staticmethod
    def _migrate_record_fields(conn: sqlite3.Connection) -> None:
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(customization_change_sets)")
        }
        for name in (
            "request_graph_input", "base_catalog_change_set_id",
            "catalog_record_fields_json",
        ):
            if name not in columns:
                conn.execute(
                    f"ALTER TABLE customization_change_sets ADD COLUMN {name} TEXT"
                )

    ensure_started = initialize

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.database_path, isolation_level=None, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self.initialize()
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except Exception:
                conn.rollback()
                raise
            else:
                conn.commit()

    def create_change_set(
        self,
        *,
        tenant_id: str,
        idempotency_key: str,
        base_commit: str,
        desired_platform_release: str,
        workspace_contract_digest: str,
        author_subject: str,
        change_set_id: Optional[str] = None,
        change_kind: str = "create",
        target_tool_name: Optional[str] = None,
        tool_target: Optional[str] = None,
        authority_session_id: Optional[str] = None,
        authority_turn_id: Optional[str] = None,
        request_graph_input: Optional[str] = None,
        base_catalog_change_set_id: Optional[str] = None,
    ) -> ChangeSet:
        row, _ = self._reserve_change_set(
            tenant_id=tenant_id, idempotency_key=idempotency_key,
            base_commit=base_commit,
            desired_platform_release=desired_platform_release,
            workspace_contract_digest=workspace_contract_digest,
            author_subject=author_subject, change_set_id=change_set_id,
            change_kind=change_kind, target_tool_name=target_tool_name,
            tool_target=tool_target,
            request_description=None, request_fingerprint=None,
            authority_session_id=authority_session_id,
            authority_turn_id=authority_turn_id,
            request_graph_input=request_graph_input,
            base_catalog_change_set_id=base_catalog_change_set_id,
        )
        return row

    def reserve_stage(
        self, *, request_description: str, request_fingerprint: str,
        create_tool_name: Optional[str] = None,
        request_graph_input: Optional[str] = None,
        base_catalog_change_set_id: Optional[str] = None,
        predecessor_base_verified: bool = False,
        **kwargs: object,
    ) -> tuple[ChangeSet, bool]:
        if kwargs.get("plan_json") is not None:
            require_nonempty(request_description, "request_description")
            if len(request_description.encode("utf-8")) > 32768:
                raise ValueError("plan description exceeds 32768 bytes")
        else:
            require_bounded(request_description, "request_description", 8000)
        if create_tool_name is not None:
            if (kwargs.get("change_kind") != "create" or kwargs.get("plan_json") is not None
                    or not isinstance(create_tool_name, str) or len(create_tool_name) > 64
                    or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", create_tool_name)):
                raise ValueError("invalid named create")
            # Keep the name and prompt in one durable request across both stores.
            request_description = f"{NAMED_CREATE_PREFIX}{create_tool_name}\n{request_description}"
        request_fingerprint = require_sha(
            request_fingerprint, 64, "request_fingerprint"
        )
        return self._reserve_change_set(
            request_description=request_description,
            request_fingerprint=request_fingerprint,
            request_graph_input=request_graph_input,
            base_catalog_change_set_id=base_catalog_change_set_id,
            predecessor_base_verified=predecessor_base_verified,
            **kwargs,
        )

    def _reserve_change_set(
        self,
        *,
        tenant_id: str,
        idempotency_key: str,
        base_commit: str,
        desired_platform_release: str,
        workspace_contract_digest: str,
        author_subject: str,
        change_set_id: Optional[str] = None,
        change_kind: str = "create",
        target_tool_name: Optional[str] = None,
        tool_target: Optional[str] = None,
        request_description: Optional[str],
        request_fingerprint: Optional[str],
        plan_json: Optional[str] = None,
        plan_digest: Optional[str] = None,
        plan_confirmation_id: Optional[str] = None,
        retry_of_change_set_id: Optional[str] = None,
        authority_session_id: Optional[str] = None,
        authority_turn_id: Optional[str] = None,
        request_graph_input: Optional[str] = None,
        base_catalog_change_set_id: Optional[str] = None,
        predecessor_base_verified: bool = False,
    ) -> tuple[ChangeSet, bool]:
        tenant_id = require_bounded(tenant_id, "tenant_id", 200)
        idempotency_key = require_bounded(idempotency_key, "idempotency_key", 200)
        base_commit = require_sha(base_commit, 40, "base_commit")
        workspace_contract_digest = require_sha(
            workspace_contract_digest, 64, "workspace_contract_digest"
        )
        desired_platform_release = require_bounded(
            desired_platform_release, "desired_platform_release", 200
        )
        author_subject = require_bounded(author_subject, "author_subject", 300)
        change_set_id = require_uuid(change_set_id or str(uuid4()))
        if change_kind not in {"create", "revise"}:
            raise ValueError("change_kind must be create or revise")
        if change_kind == "create":
            if target_tool_name is not None:
                raise ValueError("create change cannot bind a target tool")
        else:
            target_tool_name = require_bounded(
                target_tool_name or "", "target_tool_name", 64
            )
        with self._transaction() as conn:
            if retry_of_change_set_id is not None:
                failed = conn.execute(
                    "SELECT 1 FROM customization_change_sets WHERE tenant_id = ? "
                    "AND change_set_id = ? AND state = ? AND plan_digest = ?",
                    (tenant_id, retry_of_change_set_id, ChangeState.FAILED.value, plan_digest),
                ).fetchone()
                if not failed:
                    raise RetryTargetInvalidError("retry_target_invalid")
            existing = conn.execute(
                "SELECT * FROM customization_change_sets WHERE tenant_id = ? AND idempotency_key = ?",
                (tenant_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                row = self._change_set(existing)
                same_request = (
                    row.base_commit == base_commit
                    and row.desired_platform_release == desired_platform_release
                    and row.workspace_contract_digest == workspace_contract_digest
                    and row.author_subject == author_subject
                    and row.change_kind == change_kind
                    and row.target_tool_name == target_tool_name
                    and row.tool_target == tool_target
                    and row.request_fingerprint == request_fingerprint
                    and row.request_description == request_description
                    and row.plan_confirmation_id == plan_confirmation_id
                    and row.plan_digest == plan_digest
                    and row.plan_json == plan_json
                    and row.authority_session_id == authority_session_id
                    and row.authority_turn_id == authority_turn_id
                    and row.request_graph_input == request_graph_input
                    and row.base_catalog_change_set_id == base_catalog_change_set_id
                )
                if not same_request:
                    raise IdempotencyReplayError("idempotency key belongs to a different change-set request")
                return row, False
            if plan_confirmation_id is not None:
                spent = conn.execute(
                    "SELECT 1 FROM customization_change_sets WHERE tenant_id = ? "
                    "AND plan_confirmation_id = ?", (tenant_id, plan_confirmation_id),
                ).fetchone()
                if spent:
                    raise IdempotencyReplayError("plan already reserved a change set")
            if request_graph_input is not None:
                validate_graph_input(request_graph_input)
            if base_catalog_change_set_id is not None:
                predecessor_id = require_uuid(base_catalog_change_set_id)
                if predecessor_id == change_set_id:
                    raise ChangeSetConflictError("a change set cannot inherit from itself")
                predecessor = self._find_change_set(conn, tenant_id, predecessor_id)
                # The caller verified fixture-backfill descent with _base_descends_by_fixture_backfill.
                if ((predecessor.staged_commit != base_commit and not predecessor_base_verified)
                        or predecessor.state not in {
                    ChangeState.PUBLISHED, ChangeState.ROLLED_BACK,
                }):
                    raise ChangeSetConflictError("predecessor does not match the reserved base")
            conn.execute(
                "INSERT INTO customization_change_sets "
                "(change_set_id, tenant_id, idempotency_key, state, version, base_commit, "
                "desired_platform_release, workspace_contract_digest, author_subject, "
                "request_description, request_fingerprint, authority_session_id, authority_turn_id, tool_target) "
                "VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (change_set_id, tenant_id, idempotency_key, ChangeState.CREATED.value,
                 base_commit, desired_platform_release, workspace_contract_digest,
                 author_subject, request_description, request_fingerprint,
                 authority_session_id, authority_turn_id, tool_target),
            )
            conn.execute(
                "UPDATE customization_change_sets SET change_kind = ?, target_tool_name = ?, "
                "request_graph_input = ?, base_catalog_change_set_id = ?, "
                "plan_json = ?, plan_digest = ?, plan_confirmation_id = ? "
                "WHERE change_set_id = ?",
                (change_kind, target_tool_name, request_graph_input,
                 base_catalog_change_set_id, plan_json, plan_digest, plan_confirmation_id, change_set_id),
            )
            row = self._find_change_set(conn, tenant_id, change_set_id)
            self._append_audit(conn, row, None, ChangeState.CREATED, idempotency_key)
            return row, True

    def get_change_set(self, *, tenant_id: str, change_set_id: str) -> ChangeSet:
        self.initialize()
        with self._connection() as conn:
            return self._find_change_set(conn, tenant_id, change_set_id)

    def list_published_branch_change_sets(
        self, *, tenant_id: str, tool_name: Optional[str] = None, limit: int = 200, target: str = "branch",
    ) -> list[ChangeSet]:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("limit must be an integer from 1 to 500")
        query = (
            "SELECT * FROM customization_change_sets "
            "WHERE tenant_id = ? AND tool_target = ? AND state = ?"
        )
        params = [tenant_id, target, ChangeState.PUBLISHED.value]
        if tool_name is not None:
            query += " AND (target_tool_name = ? OR target_tool_name IS NULL)"
            params.append(tool_name)
        self.initialize()
        with self._connection() as conn:
            rows = conn.execute(
                query + " ORDER BY updated_at DESC, change_set_id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
            return [self._change_set(row) for row in rows]

    def get_change_set_by_idempotency(
        self, *, tenant_id: str, idempotency_key: str
    ) -> ChangeSet:
        self.initialize()
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM customization_change_sets "
                "WHERE tenant_id = ? AND idempotency_key = ?",
                (tenant_id, idempotency_key),
            ).fetchone()
            if row is None:
                raise ChangeSetNotFoundError("change set was not found")
            return self._change_set(row)

    def insert_stage_grant(
        self, *, tenant_id: str, change_set_id: str, author_subject: str,
        tier: str, binding_digest: str, authority_session_id: str,
        authority_turn_id: str, issued_ms: int, expires_ms: int,
    ) -> bool:
        with self._transaction() as conn:
            result = conn.execute(
                "INSERT OR IGNORE INTO customization_stage_grants "
                "(change_set_id, tenant_id, author_subject, tier, binding_digest, "
                "authority_session_id, authority_turn_id, issued_ms, expires_ms) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (change_set_id, tenant_id, author_subject, tier, binding_digest,
                 authority_session_id, authority_turn_id, issued_ms, expires_ms),
            )
            if result.rowcount != 1:
                return False
            row = self._find_change_set(conn, tenant_id, change_set_id)
            self._append_audit(conn, row, row.state, row.state,
                               f"stage-grant-issued:{change_set_id}", "stage_grant_issued")
            return True

    def get_stage_grant(self, tenant_id: str, change_set_id: str) -> dict | None:
        self.initialize()
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM customization_stage_grants "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (tenant_id, change_set_id),
            ).fetchone()
            return dict(row) if row is not None else None

    def revoke_stage_grants_for_turn(
        self, *, tenant_id: str, authority_session_id: str,
        authority_turn_id: str, reason: str, now_ms: int,
    ) -> int:
        with self._transaction() as conn:
            rows = conn.execute(
                "UPDATE customization_stage_grants SET revoked_ms = ?, revoked_reason = ? "
                "WHERE tenant_id = ? AND authority_session_id = ? "
                "AND authority_turn_id = ? AND revoked_ms IS NULL RETURNING change_set_id",
                (now_ms, reason, tenant_id, authority_session_id, authority_turn_id),
            ).fetchall()
            for grant in rows:
                row = self._find_change_set(conn, tenant_id, grant["change_set_id"])
                self._append_audit(conn, row, row.state, row.state,
                                   f"stage-grant-cancelled:{row.change_set_id}",
                                   "stage_grant_cancelled")
            return len(rows)

    def consume_stage_grant(
        self, *, tenant_id: str, change_set_id: str, owner: str,
        attempt: int, binding_digest: str, now_ms: int,
    ) -> bool:
        with self._transaction() as conn:
            result = conn.execute(
                "UPDATE customization_stage_grants SET dispatches = dispatches + 1, "
                "last_attempt = ? WHERE tenant_id = ? AND change_set_id = ? "
                "AND binding_digest = ? AND revoked_ms IS NULL AND expires_ms > ? "
                "AND dispatches < 2 AND last_attempt < ? AND EXISTS "
                "(SELECT 1 FROM customization_change_sets c WHERE c.tenant_id = ? "
                "AND c.change_set_id = ? AND c.state = 'staging' "
                "AND c.stage_lease_owner = ? AND c.stage_lease_expires_at > ? "
                "AND c.stage_attempt = ?)",
                (attempt, tenant_id, change_set_id, binding_digest, now_ms, attempt,
                 tenant_id, change_set_id, owner, now_ms, attempt),
            )
            if result.rowcount != 1:
                return False
            row = self._find_change_set(conn, tenant_id, change_set_id)
            self._append_audit(conn, row, row.state, row.state,
                               f"stage-grant-consumed:{change_set_id}:{attempt}",
                               "stage_grant_consumed")
            return True

    def withdraw_stage(
        self, *, tenant_id: str, change_set_id: str, author_subject: str, now_ms: int,
    ) -> dict[str, bool]:
        with self._transaction() as conn:
            row = self._find_change_set(conn, tenant_id, change_set_id)
            if row.author_subject != author_subject:
                return {"withdrawn": False, "revoked": False}
            grant = conn.execute(
                "SELECT dispatches, revoked_ms FROM customization_stage_grants "
                "WHERE tenant_id = ? AND change_set_id = ? AND author_subject = ?",
                (tenant_id, change_set_id, author_subject),
            ).fetchone()
            if grant is None:
                return {"withdrawn": False, "revoked": False}
            if grant["revoked_ms"] is not None:
                return {"withdrawn": False, "revoked": True}
            if row.state is not ChangeState.STAGING:
                return {"withdrawn": False, "revoked": False}
            result = conn.execute(
                "UPDATE customization_stage_grants SET revoked_ms = ?, revoked_reason = 'withdrawn' "
                "WHERE tenant_id = ? AND change_set_id = ? AND author_subject = ? "
                "AND revoked_ms IS NULL",
                (now_ms, tenant_id, change_set_id, author_subject),
            )
            if result.rowcount != 1:
                return {"withdrawn": False, "revoked": False}
            if (row.stage_attempt != 0 or grant["dispatches"] != 0
                    or (row.stage_lease_owner and row.stage_lease_expires_at is not None
                        and row.stage_lease_expires_at > now_ms)):
                self._append_audit(conn, row, row.state, row.state,
                                   f"stage-grant-withdrawn:{change_set_id}:{row.stage_attempt}",
                                   "stage_grant_withdrawn")
                return {"withdrawn": False, "revoked": True}
            self._transition_row(
                conn, row, ChangeState.FAILED, row.version,
                f"stage-grant-withdrawn:{change_set_id}:{row.stage_attempt}",
                expected_state=ChangeState.STAGING, reason_code="stage_grant_withdrawn",
            )
            conn.execute(
                "UPDATE customization_change_sets SET stage_lease_owner = NULL, "
                "stage_lease_expires_at = NULL, stage_error_code = 'stage_grant_withdrawn', "
                "stage_error_message = NULL, stage_error_retryable = ?, stage_phase = 'failed', "
                "stage_finished_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (False, tenant_id, change_set_id),
            )
            return {"withdrawn": True, "revoked": True}

    # Deleting a built tool is a soft delete with no schema change: the staged row ends
    # in the terminal REJECTED state (so it can never be reviewed, published or have its
    # source read) and the audit trail carries the tombstone reason code. Idempotent.
    TOOL_DELETED_REASON = "tool_deleted"

    def _project_plugin_references(self, conn: Any, tenant_id: str, change_set_id: str) -> int:
        """Live project plugin rows recorded from this change set (none outside PostgreSQL)."""
        return 0

    def change_set_deleted(self, *, tenant_id: str, change_set_id: str) -> bool:
        self.initialize()
        with self._connection() as conn:
            row = conn.execute(
                "SELECT 1 AS hit FROM customization_audit_events WHERE tenant_id = ? "
                "AND change_set_id = ? AND reason_code = ? LIMIT 1",
                (tenant_id, change_set_id, self.TOOL_DELETED_REASON),
            ).fetchone()
        return row is not None

    def delete_staged(
        self, *, tenant_id: str, change_set_id: str, actor_subject: str, actor_role: str,
    ) -> dict[str, Any]:
        """Delete a built, unpublished tool. Refuses anything published or on its way there.

        Returns ``{"deleted": True, "already": bool}`` or raises CustomizationStoreError
        subclasses; the caller maps ``reason`` codes to HTTP refusals.
        """
        actor_subject = require_bounded(actor_subject, "actor_subject", 300)
        idempotency_key = f"tool-deleted:{change_set_id}"
        with self._transaction() as conn:
            row = self._find_change_set(conn, tenant_id, change_set_id)
            deleted = conn.execute(
                "SELECT 1 AS hit FROM customization_audit_events WHERE tenant_id = ? "
                "AND change_set_id = ? AND reason_code = ? LIMIT 1",
                (tenant_id, change_set_id, self.TOOL_DELETED_REASON),
            ).fetchone()
            if deleted is not None:
                return {"deleted": True, "already": True}
            if row.state in (ChangeState.PUBLISHED, ChangeState.ROLLED_BACK):
                return {"deleted": False, "reason": "tool_published"}
            if row.state in (ChangeState.AWAITING_APPROVAL, ChangeState.APPROVED,
                             ChangeState.PUBLISHING):
                return {"deleted": False, "reason": "tool_publication_pending"}
            if row.state in (ChangeState.CREATED, ChangeState.STAGING):
                return {"deleted": False, "reason": "tool_build_in_progress"}
            if row.state is not ChangeState.STAGED or row.change_kind not in {"create", "revise"}:
                return {"deleted": False, "reason": "tool_not_deletable"}
            publication = conn.execute(
                "SELECT status FROM customization_publication_requests "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (tenant_id, change_set_id),
            ).fetchone()
            if publication is not None and publication["status"] != "denied":
                return {"deleted": False, "reason": "tool_publication_pending"}
            if self._project_plugin_references(conn, tenant_id, change_set_id) > 0:
                return {"deleted": False, "reason": "tool_in_use"}
            self._transition_row(
                conn, row, ChangeState.REJECTED, row.version, idempotency_key,
                expected_state=ChangeState.STAGED, reason_code=self.TOOL_DELETED_REASON,
                audit_fields={"deleted_by": actor_subject, "deleted_by_role": actor_role},
            )
            return {"deleted": True, "already": False}

    def stage_queue_depth(self) -> int:
        self.initialize()
        with self._connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS depth FROM customization_change_sets "
                "WHERE state = ? AND NOT EXISTS "
                "(SELECT 1 FROM customization_removal_requests "
                "WHERE customization_removal_requests.tenant_id = "
                "customization_change_sets.tenant_id AND "
                "customization_removal_requests.change_set_id = "
                "customization_change_sets.change_set_id)",
                (ChangeState.STAGING.value,),
            ).fetchone()
            return int(row["depth"])

    def stage_queue_ahead(self, change: ChangeSet) -> int:
        self.initialize()
        with self._connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS ahead FROM customization_change_sets "
                "WHERE state = ? AND NOT (tenant_id = ? AND change_set_id = ?) "
                "AND NOT EXISTS (SELECT 1 FROM customization_removal_requests "
                "WHERE customization_removal_requests.tenant_id = "
                "customization_change_sets.tenant_id AND "
                "customization_removal_requests.change_set_id = "
                "customization_change_sets.change_set_id) "
                "AND ((stage_lease_owner IS NOT NULL AND stage_lease_expires_at > ?) "
                "OR created_at < ? OR (created_at = ? AND change_set_id < ?))",
                (ChangeState.STAGING.value, change.tenant_id, change.change_set_id,
                 int(time.time() * 1000), change.created_at, change.created_at,
                 change.change_set_id),
            ).fetchone()
            return int(row["ahead"])

    def _fail_abandoned_sync_stages(self, conn: Any, now_ms: int) -> None:
        """FAIL every STAGING row whose synchronous lease expired (bounded batch).

        Its caller died mid-call; its turn, budget and credential are gone, so
        the only safe end is terminal. The sync owner stays on the row until a
        terminal write clears it, and claim_stage never selects a sync-owned
        row, so a batch left for a later claim is still never dispatched.
        """
        rows = conn.execute(
            "SELECT tenant_id, change_set_id FROM customization_change_sets "
            f"WHERE state = ? AND {_SYNC_OWNER_CLAIMED} AND stage_lease_expires_at <= ? "
            f"ORDER BY stage_lease_expires_at LIMIT {_ABANDONED_SYNC_BATCH}",
            (ChangeState.STAGING.value, now_ms),
        ).fetchall()
        for item in rows:
            row = self._find_change_set(conn, item["tenant_id"], item["change_set_id"])
            self._transition_row(
                conn, row, ChangeState.FAILED, row.version,
                f"stage-failed:{row.idempotency_key}:{row.stage_attempt}",
                expected_state=ChangeState.STAGING, reason_code=SYNC_STAGE_ABANDONED,
            )
            conn.execute(
                "UPDATE customization_change_sets SET stage_lease_owner = NULL, "
                "stage_lease_expires_at = NULL, stage_error_code = ?, "
                "stage_error_message = NULL, stage_error_retryable = ?, stage_phase = 'failed', "
                "stage_finished_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (SYNC_STAGE_ABANDONED, True, item["tenant_id"], item["change_set_id"]),
            )

    def claim_stage(
        self, *, owner: str, lease_seconds: float = 30.0,
        fair: bool = False, exclude_tenants: Sequence[str] = (),
    ) -> ChangeSet | None:
        owner = require_bounded(owner, "owner", 300)
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        now_ms = int(time.time() * 1000)
        expires_ms = now_ms + int(lease_seconds * 1000)
        with self._transaction() as conn:
            # Same transaction as the claim: an abandoned synchronous stage is
            # FAILED before any candidate is chosen, and the candidate filter
            # below never admits a sync-owned row at all, so no claim, retry or
            # worker restart can ever dispatch one.
            self._fail_abandoned_sync_stages(conn, now_ms)
            fair_sql = ""
            fair_params = ()
            order_sql = "created_at, change_set_id"
            if fair:
                fair_sql = (
                    "AND NOT EXISTS (SELECT 1 FROM customization_change_sets AS live "
                    "WHERE live.tenant_id = customization_change_sets.tenant_id "
                    "AND live.change_set_id <> customization_change_sets.change_set_id "
                    "AND live.state = ? AND live.stage_lease_owner IS NOT NULL "
                    "AND live.stage_lease_expires_at > ?) "
                )
                fair_params = (ChangeState.STAGING.value, now_ms)
                if exclude_tenants:
                    fair_sql += "AND tenant_id NOT IN (" + ", ".join("?" for _ in exclude_tenants) + ") "
                    fair_params += tuple(exclude_tenants)
                last_service = (
                    "COALESCE((SELECT MAX(served.stage_started_at) "
                    "FROM customization_change_sets AS served "
                    "WHERE served.tenant_id = customization_change_sets.tenant_id), '')"
                )
                # Virtual FIFO moves a tenant's next job behind every arrival
                # before its last service, while new arrivals cannot starve it.
                order_sql = (
                    f"CASE WHEN created_at > {last_service} THEN created_at "
                    f"ELSE {last_service} END, created_at, change_set_id"
                )
            candidate = conn.execute(
                "SELECT tenant_id, change_set_id FROM customization_change_sets "
                "WHERE state = ? AND stage_next_attempt_at <= ? "
                "AND (stage_lease_owner IS NULL OR stage_lease_expires_at <= ?) "
                f"AND NOT ({_SYNC_OWNER_CLAIMED}) "
                "AND NOT EXISTS (SELECT 1 FROM customization_removal_requests "
                "WHERE customization_removal_requests.tenant_id = "
                "customization_change_sets.tenant_id AND "
                "customization_removal_requests.change_set_id = "
                "customization_change_sets.change_set_id) "
                + fair_sql + "ORDER BY " + order_sql + " LIMIT 1",
                (ChangeState.STAGING.value, now_ms, now_ms) + fair_params,
            ).fetchone()
            if candidate is None:
                return None
            updated = conn.execute(
                "UPDATE customization_change_sets SET stage_lease_owner = ?, "
                "stage_lease_expires_at = ?, stage_heartbeat_at = ?, "
                "stage_attempt = stage_attempt + 1, stage_phase = 'authoring', "
                "compile_summary_json = NULL, "
                "stage_error_code = NULL, stage_error_message = NULL, "
                "stage_error_retryable = ?, "
                "stage_started_at = COALESCE(stage_started_at, "
                "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')), "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                "WHERE tenant_id = ? AND change_set_id = ? AND state = ? "
                "AND (stage_lease_owner IS NULL OR stage_lease_expires_at <= ?) "
                f"AND NOT ({_SYNC_OWNER_CLAIMED}) "
                "AND NOT EXISTS (SELECT 1 FROM customization_removal_requests "
                "WHERE customization_removal_requests.tenant_id = "
                "customization_change_sets.tenant_id AND "
                "customization_removal_requests.change_set_id = "
                "customization_change_sets.change_set_id)",
                (owner, expires_ms, now_ms, False, candidate["tenant_id"],
                 candidate["change_set_id"], ChangeState.STAGING.value, now_ms),
            )
            if updated.rowcount != 1:
                return None
            return self._find_change_set(
                conn, candidate["tenant_id"], candidate["change_set_id"]
            )

    def _lease_sync_row(
        self, conn: Any, *, tenant_id: str, change_set_id: str, owner: str, lease_seconds: float,
    ) -> ChangeSet | None:
        owner = require_bounded(owner, "owner", 300)
        if not is_sync_stage_owner(owner):
            raise ValueError("owner must carry the synchronous stage prefix")
        if not (0 < lease_seconds <= 3600):
            raise ValueError("lease_seconds must be in (0, 3600]")
        now_ms = int(time.time() * 1000)
        expires_ms = now_ms + int(lease_seconds * 1000)
        updated = conn.execute(
            "UPDATE customization_change_sets SET stage_lease_owner = ?, "
            "stage_lease_expires_at = ?, stage_heartbeat_at = ?, "
            "stage_attempt = stage_attempt + 1, stage_phase = 'authoring', "
            "compile_summary_json = NULL, "
            "stage_error_code = NULL, stage_error_message = NULL, "
            "stage_error_retryable = ?, "
            "stage_started_at = COALESCE(stage_started_at, "
            "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')), "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
            "WHERE tenant_id = ? AND change_set_id = ? AND state = ? "
            "AND (stage_lease_owner IS NULL OR stage_lease_expires_at <= ?) "
            # Never take over a synchronous build's row, live or expired: its
            # model work may have run; only the worker's reaper resolves it.
            f"AND NOT ({_SYNC_OWNER_CLAIMED})",
            (owner, expires_ms, now_ms, False, tenant_id, change_set_id,
             ChangeState.STAGING.value, now_ms),
        )
        if updated.rowcount != 1:
            return None
        return self._find_change_set(conn, tenant_id, change_set_id)

    def stage_sync_reserved(
        self, *, tenant_id: str, change_set_id: str, expected_version: int,
        idempotency_key: str, owner: str, lease_seconds: float,
    ) -> ChangeSet | None:
        """Move a CREATED reservation to STAGING already leased to its synchronous caller.

        Transition and lease commit in ONE transaction, so the stage worker can
        never observe this row as an unleased STAGING row (PR 4243 critic: the
        worker could claim it between a bare transition and a later lease).
        None when another live lease holds the row: the caller starts nothing.
        """
        with self._transaction() as conn:
            row = self._find_change_set(conn, tenant_id, change_set_id)
            self._transition_row(
                conn, row, ChangeState.STAGING, expected_version, idempotency_key,
                expected_state=ChangeState.CREATED,
            )
            return self._lease_sync_row(
                conn, tenant_id=tenant_id, change_set_id=change_set_id,
                owner=owner, lease_seconds=lease_seconds,
            )

    def claim_sync_stage(
        self, *, tenant_id: str, change_set_id: str, owner: str, lease_seconds: float,
    ) -> ChangeSet | None:
        """Claim an existing STAGING row (a replay) for its synchronous caller.

        None when any live lease (a worker, or another synchronous call) holds it.
        One conditional UPDATE, so two claimants can never both win.
        """
        with self._transaction() as conn:
            return self._lease_sync_row(
                conn, tenant_id=tenant_id, change_set_id=change_set_id,
                owner=owner, lease_seconds=lease_seconds,
            )

    def stage_queue_stats(self) -> dict[str, int]:
        self.initialize()
        now = time.time()
        now_ms = int(now * 1000)
        with self._connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(CASE WHEN stage_lease_owner IS NOT NULL "
                "AND stage_lease_expires_at > ? THEN 1 ELSE 0 END), 0) AS running, "
                "COALESCE(SUM(CASE WHEN stage_lease_owner IS NOT NULL "
                "AND stage_lease_expires_at > ? THEN 0 ELSE 1 END), 0) AS depth, "
                "MIN(CASE WHEN stage_lease_owner IS NOT NULL "
                "AND stage_lease_expires_at > ? THEN NULL ELSE created_at END) AS oldest "
                "FROM customization_change_sets WHERE state = ? "
                "AND NOT EXISTS (SELECT 1 FROM customization_removal_requests "
                "WHERE customization_removal_requests.tenant_id = "
                "customization_change_sets.tenant_id AND "
                "customization_removal_requests.change_set_id = "
                "customization_change_sets.change_set_id)",
                (now_ms, now_ms, now_ms, ChangeState.STAGING.value),
            ).fetchone()
        oldest_wait_s = 0
        if row["oldest"] is not None:
            oldest = datetime.fromisoformat(row["oldest"].replace("Z", "+00:00"))
            oldest_wait_s = max(0, int(now - oldest.replace(tzinfo=timezone.utc).timestamp()))
        return {"running": int(row["running"]), "depth": int(row["depth"]), "oldest_wait_s": oldest_wait_s}

    def stage_failure_history(self, *, tenant_id: str, change_set_id: str) -> list[StageAttemptFailure]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM customization_stage_attempt_history "
                "WHERE tenant_id = ? AND change_set_id = ? ORDER BY failed_version, attempt",
                (tenant_id, change_set_id),
            ).fetchall()
            return [StageAttemptFailure(**{**dict(row), "retryable": bool(row["retryable"])}) for row in rows]

    def retry_stage(
        self, *, tenant_id: str, change_set_id: str, author_subject: str,
        expected_version: int, expected_attempt: int,
        authority_session_id: str, authority_turn_id: str,
        admit: Callable[[], None],
    ) -> ChangeSet:
        """One explicit retry, serialized by the existing store write fence.

        This is deliberately separate from the generic terminal-state transition.
        Admission runs only for the winning retry while the same fence is held.
        """
        with self._transaction() as conn:
            row = self._find_change_set(conn, tenant_id, change_set_id)
            if row.author_subject != author_subject:
                raise ChangeSetNotFoundError("request not found")
            prior = conn.execute(
                "SELECT * FROM customization_stage_attempt_history "
                "WHERE tenant_id = ? AND change_set_id = ? AND failed_version = ? AND attempt = ?",
                (tenant_id, change_set_id, expected_version, expected_attempt),
            ).fetchone()
            if prior is not None and row.state is ChangeState.STAGING:
                return row
            if (row.state is not ChangeState.FAILED or not row.stage_error_retryable
                    or row.version != expected_version or row.stage_attempt != expected_attempt
                    or row.staged_commit or row.catalog_digest or not row.request_description
                    or row.stage_lease_owner):
                raise ChangeSetConflictError("request is not available for this retry")
            if (row.authority_session_id, row.authority_turn_id) == (authority_session_id, authority_turn_id):
                raise ChangeSetConflictError("retry requires fresh turn authority")
            admit()
            conn.execute(
                "INSERT INTO customization_stage_attempt_history "
                "(tenant_id, change_set_id, failed_version, attempt, reason_code, reason_message, "
                "retryable, authority_session_id, authority_turn_id, finished_at, "
                "retry_authority_session_id, retry_authority_turn_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (tenant_id, change_set_id, row.version, row.stage_attempt, row.stage_error_code,
                 row.stage_error_message, row.stage_error_retryable, row.authority_session_id,
                 row.authority_turn_id, row.stage_finished_at, authority_session_id, authority_turn_id),
            )
            updated = conn.execute(
                "UPDATE customization_change_sets SET state = ?, version = version + 1, "
                "authority_session_id = ?, authority_turn_id = ?, stage_phase = 'queued', "
                "compile_summary_json = NULL, "
                "stage_next_attempt_at = 0, stage_error_code = NULL, stage_error_message = NULL, "
                "stage_error_retryable = ?, stage_finished_at = NULL, "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                "WHERE tenant_id = ? AND change_set_id = ? AND state = ? AND version = ? AND stage_attempt = ?",
                (ChangeState.STAGING.value, authority_session_id, authority_turn_id, False,
                 tenant_id, change_set_id, ChangeState.FAILED.value, expected_version, expected_attempt),
            )
            if updated.rowcount != 1:
                raise ChangeSetConflictError("request changed during retry")
            result = self._find_change_set(conn, tenant_id, change_set_id)
            self._append_audit(conn, result, ChangeState.FAILED, ChangeState.STAGING,
                               f"stage-retry:{change_set_id}:{expected_version}:{expected_attempt}")
            return result

    def stage_base_correction_used(self, *, tenant_id: str, change_set_id: str) -> bool:
        with self._connection() as conn:
            return conn.execute(
                "SELECT 1 FROM customization_audit_events "
                "WHERE tenant_id = ? AND change_set_id = ? AND reason_code = ?",
                (tenant_id, change_set_id, "stage_base_corrected"),
            ).fetchone() is not None

    def rebase_unstaged_claim(
        self, change: ChangeSet, *, owner: str, base_commit: str,
    ) -> Optional[ChangeSet]:
        """Atomically correct one live, independent Studio claim and mark it durably."""
        base_commit = require_sha(base_commit, 40, "base_commit")
        with self._transaction() as conn:
            row = self._find_change_set(conn, change.tenant_id, change.change_set_id)
            if (row.state is not ChangeState.STAGING or row.staged_commit is not None
                    or row.tool_target not in {None, "studio"}
                    or row.base_catalog_change_set_id is not None
                    or row.stage_lease_owner != owner or change.stage_lease_owner != owner
                    or row.stage_attempt != change.stage_attempt
                    or row.version != change.version or row.base_commit != change.base_commit
                    or (row.stage_lease_expires_at or 0) <= int(time.time() * 1000)
                    or base_commit == row.base_commit):
                return None
            if conn.execute(
                "SELECT 1 FROM customization_audit_events "
                "WHERE tenant_id = ? AND change_set_id = ? AND reason_code = ?",
                (row.tenant_id, row.change_set_id, "stage_base_corrected"),
            ).fetchone() is not None:
                return None
            if conn.execute(
                "SELECT 1 FROM customization_removal_requests WHERE tenant_id = ? AND change_set_id = ?",
                (row.tenant_id, row.change_set_id),
            ).fetchone() is not None:
                return None
            result = conn.execute(
                "UPDATE customization_change_sets SET base_commit = ?, version = version + 1, "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                "WHERE tenant_id = ? AND change_set_id = ? AND state = ? "
                "AND staged_commit IS NULL AND stage_lease_owner = ? AND stage_attempt = ? "
                "AND version = ? AND base_commit = ? AND stage_lease_expires_at > ?",
                (base_commit, row.tenant_id, row.change_set_id, ChangeState.STAGING.value,
                 owner, change.stage_attempt, change.version, change.base_commit,
                 int(time.time() * 1000)),
            )
            if result.rowcount != 1:
                return None
            corrected = self._find_change_set(conn, row.tenant_id, row.change_set_id)
            self._append_audit(
                conn, corrected, ChangeState.STAGING, ChangeState.STAGING,
                f"stage-base-corrected:{row.change_set_id}", "stage_base_corrected",
            )
            return corrected

    def heartbeat_stage(
        self, *, tenant_id: str, change_set_id: str, owner: str,
        lease_seconds: float = 30.0,
    ) -> bool:
        now_ms = int(time.time() * 1000)
        expires_ms = now_ms + int(lease_seconds * 1000)
        with self._transaction() as conn:
            result = conn.execute(
                "UPDATE customization_change_sets SET stage_lease_expires_at = ?, "
                "stage_heartbeat_at = ?, "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                "WHERE tenant_id = ? AND change_set_id = ? AND state = ? "
                "AND stage_lease_owner = ? AND stage_lease_expires_at > ?",
                (expires_ms, now_ms, tenant_id, change_set_id,
                 ChangeState.STAGING.value, owner, now_ms),
            )
            return result.rowcount == 1

    def record_compile_summary(
        self, change: ChangeSet, summary_json: str, *, staged_commit: str | None,
    ) -> None:
        # The successful harness callback may have already staged this commit
        # and released the lease before the HTTP response carries its history.
        with self._transaction() as conn:
            conn.execute(
                "UPDATE customization_change_sets SET compile_summary_json = ? "
                "WHERE tenant_id = ? AND change_set_id = ? AND tool_target IN ('branch', 'archicad', 'revit') "
                "AND stage_attempt = ? AND compile_summary_json IS NULL "
                "AND ((state = 'staging' AND version = ?) OR staged_commit = ?)",
                (summary_json, change.tenant_id, change.change_set_id,
                 change.stage_attempt, change.version, staged_commit),
            )

    def record_stage_model(
        self, change: ChangeSet, model_id: str, *, staged_commit: str,
    ) -> None:
        """Persist authoring model_id on the staged audit event (write-once, no migration)."""
        cleaned = clean_model_id(model_id)
        if cleaned is None:
            return
        try:
            staged_commit = require_sha(staged_commit, 40, "staged_commit")
        except ValueError:
            return
        with self._transaction() as conn:
            event = conn.execute(
                "SELECT event_id, payload_json FROM customization_audit_events "
                "WHERE tenant_id = ? AND change_set_id = ? AND next_state = ? AND staged_commit = ? "
                "ORDER BY created_at DESC, event_id DESC LIMIT 1",
                (change.tenant_id, change.change_set_id, ChangeState.STAGED.value, staged_commit),
            ).fetchone()
            if event is None:
                return
            try:
                payload = json.loads(event["payload_json"])
            except (TypeError, ValueError):
                return
            if not isinstance(payload, dict) or payload.get("model_id"):
                return
            payload["model_id"] = cleaned
            conn.execute(
                "UPDATE customization_audit_events SET payload_json = ? WHERE event_id = ?",
                (json.dumps(payload, sort_keys=True), event["event_id"]),
            )

    def get_stage_model(
        self, *, tenant_id: str, change_set_id: str, staged_commit: Optional[str],
    ) -> Optional[str]:
        """Read the persisted authoring model_id for a staged commit, if recorded."""
        if not staged_commit:
            return None
        with self._connection() as conn:
            row = conn.execute(
                "SELECT payload_json FROM customization_audit_events "
                "WHERE tenant_id = ? AND change_set_id = ? AND next_state = ? AND staged_commit = ? "
                "ORDER BY created_at DESC, event_id DESC LIMIT 1",
                (tenant_id, change_set_id, ChangeState.STAGED.value, staged_commit),
            ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            return None
        return clean_model_id(payload.get("model_id")) if isinstance(payload, dict) else None

    def complete_stage_claim(
        self, *, tenant_id: str, change_set_id: str, owner: str,
    ) -> bool:
        with self._transaction() as conn:
            result = conn.execute(
                "UPDATE customization_change_sets SET stage_lease_owner = NULL, "
                "stage_lease_expires_at = NULL, stage_phase = 'staged', "
                "stage_finished_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                "WHERE tenant_id = ? AND change_set_id = ? AND state = ? "
                "AND stage_lease_owner = ?",
                (tenant_id, change_set_id, ChangeState.STAGED.value, owner),
            )
            return result.rowcount == 1

    def defer_stage_claim(
        self, *, tenant_id: str, change_set_id: str, owner: str,
        reason_code: str, delay_seconds: float,
    ) -> bool:
        reason_code = require_bounded(reason_code, "reason_code", 200)
        next_ms = int((time.time() + max(delay_seconds, 0.0)) * 1000)
        with self._transaction() as conn:
            result = conn.execute(
                "UPDATE customization_change_sets SET stage_lease_owner = NULL, "
                "stage_lease_expires_at = NULL, stage_next_attempt_at = ?, "
                "stage_error_code = ?, stage_error_retryable = ?, "
                "stage_phase = 'queued', "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                "WHERE tenant_id = ? AND change_set_id = ? AND state = ? "
                "AND stage_lease_owner = ?",
                (next_ms, reason_code, True, tenant_id, change_set_id,
                 ChangeState.STAGING.value, owner),
            )
            return result.rowcount == 1

    def fail_stage_claim(
        self, *, tenant_id: str, change_set_id: str, owner: str,
        reason_code: str, retryable: bool, reason_message: str | None = None,
    ) -> ChangeSet | None:
        reason_code = require_bounded(reason_code, "reason_code", 200)
        if reason_message is not None:
            reason_message = require_bounded(reason_message, "reason_message", 500)
        with self._transaction() as conn:
            row = self._find_change_set(conn, tenant_id, change_set_id)
            if row.state is not ChangeState.STAGING or row.stage_lease_owner != owner:
                return None
            failed = self._transition_row(
                conn, row, ChangeState.FAILED, row.version,
                f"stage-failed:{row.idempotency_key}:{row.stage_attempt}",
                expected_state=ChangeState.STAGING, reason_code=reason_code,
            )
            conn.execute(
                "UPDATE customization_change_sets SET stage_lease_owner = NULL, "
                "stage_lease_expires_at = NULL, stage_error_code = ?, "
                "stage_error_message = ?, "
                "stage_error_retryable = ?, stage_phase = 'failed', "
                "stage_finished_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (reason_code, reason_message, bool(retryable),
                 tenant_id, change_set_id),
            )
            return self._find_change_set(conn, tenant_id, change_set_id)

    def transition(
        self,
        *,
        tenant_id: str,
        change_set_id: str,
        next_state: ChangeState | str,
        expected_version: int,
        idempotency_key: str,
        expected_state: ChangeState | str | None = None,
        approver_subject: Optional[str] = None,
        reason_code: Optional[str] = None,
    ) -> ChangeSet:
        try:
            staged_transition = ChangeState(next_state) == ChangeState.STAGED
        except ValueError:
            staged_transition = False
        if staged_transition:
            row = self.get_change_set(tenant_id=tenant_id, change_set_id=change_set_id)
            if row.request_graph_input is not None or row.base_catalog_change_set_id is not None:
                raise InvalidTransitionError("metadata staging requires record_staged")
        return self._transition(
            tenant_id=tenant_id,
            change_set_id=change_set_id,
            next_state=next_state,
            expected_version=expected_version,
            idempotency_key=idempotency_key,
            expected_state=expected_state,
            approver_subject=approver_subject,
            reason_code=reason_code,
        )

    def record_staged(
        self,
        *,
        tenant_id: str,
        change_set_id: str,
        expected_version: int,
        idempotency_key: str,
        staged_commit: str,
        catalog_digest: str,
        platform_release: str,
        workspace_contract_digest: str,
        stage_lease_owner: Optional[str] = None,
        stage_attempt: Optional[int] = None,
        catalog_record_fields_json: Optional[str] = None,
        compile_summary_json: Optional[str] = None,
        author_model: Optional[str] = None,
    ) -> ChangeSet:
        validation_failure = None
        try:
            staged_commit = require_sha(staged_commit, 40, "staged_commit")
            catalog_digest = require_sha(catalog_digest, 64, "catalog_digest")
            platform_release = require_bounded(platform_release, "platform_release", 200)
            workspace_contract_digest = require_sha(
                workspace_contract_digest, 64, "workspace_contract_digest"
            )
        except ValueError as exc:
            validation_failure = exc
        if catalog_record_fields_json is None and validation_failure is not None:
            raise validation_failure
        with self._transaction() as conn:
            try:
                row = self._find_change_set(conn, tenant_id, change_set_id)
            except ChangeSetNotFoundError:
                if validation_failure is not None:
                    raise validation_failure
                raise
            metadata = (
                row.request_graph_input is not None
                or row.base_catalog_change_set_id is not None
                or row.catalog_record_fields_json is not None
                or catalog_record_fields_json is not None
            )
            if not metadata and validation_failure is not None:
                raise validation_failure
            if metadata:
                existing_event = conn.execute(
                    "SELECT * FROM customization_audit_events "
                    "WHERE tenant_id = ? AND idempotency_key = ?",
                    (tenant_id, idempotency_key),
                ).fetchone()
                if existing_event is not None:
                    event = event_from_row(existing_event)
                    snapshot = None
                    snapshot_matches = True
                    if catalog_record_fields_json is not None:
                        try:
                            snapshot = canonicalize_catalog_record_fields(
                                parse_catalog_record_fields_json(catalog_record_fields_json)
                            )
                        except ToolRecordFieldError:
                            snapshot_matches = False
                    if (event.change_set_id != row.change_set_id
                            or event.next_state != ChangeState.STAGED
                            or not snapshot_matches
                            or row.catalog_record_fields_json != snapshot
                            or event.staged_commit != staged_commit
                            or event.catalog_digest != catalog_digest
                            or event.platform_release != platform_release
                            or event.workspace_contract_digest != workspace_contract_digest):
                        raise IdempotencyReplayError("staging completion replay changed")
                    # Lease cleanup is part of the first completion; a replay
                    # from its worker must still name the same generation.
                    if stage_lease_owner is not None and row.stage_attempt != stage_attempt:
                        raise ChangeSetConflictError(
                            "stage worker lease generation is no longer authoritative"
                        )
                    return row
                if row.state != ChangeState.STAGING:
                    raise ChangeSetConflictError("metadata staging completion is immutable")
            if validation_failure is not None:
                raise validation_failure
            snapshot = None
            if catalog_record_fields_json is not None:
                snapshot = canonicalize_catalog_record_fields(
                    parse_catalog_record_fields_json(catalog_record_fields_json)
                )
            if metadata:
                if (row.request_graph_input is not None
                        or row.base_catalog_change_set_id is not None) and snapshot is None:
                    raise ChangeSetConflictError("metadata staging requires a snapshot")
            if stage_lease_owner is not None:
                now_ms = int(time.time() * 1000)
                if (row.stage_lease_owner != stage_lease_owner
                        or row.stage_attempt != stage_attempt
                        or (row.stage_lease_expires_at or 0) <= now_ms):
                    raise ChangeSetConflictError(
                        "stage worker lease generation is no longer authoritative"
                    )
            if row.workspace_contract_digest != workspace_contract_digest:
                raise ChangeSetConflictError("workspace contract digest does not match the reserved change set")
            if row.desired_platform_release != platform_release:
                raise ChangeSetConflictError("platform release does not match the reserved change set")
            if metadata:
                conn.execute(
                    "UPDATE customization_change_sets SET catalog_record_fields_json = ? "
                    "WHERE tenant_id = ? AND change_set_id = ?",
                    (snapshot, tenant_id, change_set_id),
                )
            cleaned_model = clean_model_id(author_model)
            self._transition_row(
                conn, row, ChangeState.STAGED, expected_version, idempotency_key,
                staged_commit=staged_commit, catalog_digest=catalog_digest,
                audit_fields=({"model_id": cleaned_model} if cleaned_model else None),
            )
            conn.execute(
                "UPDATE customization_change_sets SET stage_lease_owner = NULL, "
                "stage_lease_expires_at = NULL, stage_phase = 'staged', "
                "stage_finished_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), "
                "compile_summary_json = COALESCE(compile_summary_json, ?) "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (compile_summary_json, tenant_id, change_set_id),
            )
            return self._find_change_set(conn, tenant_id, change_set_id)

    def record_ui_save_staged(
        self,
        *,
        tenant_id: str,
        parent_change_set_id: str,
        expected_parent_commit: str,
        expected_parent_row_version: Optional[int] = None,
        change_set_id: str,
        idempotency_key: str,
        base_commit: str,
        staged_commit: str,
        catalog_digest: str,
        desired_platform_release: str,
        workspace_contract_digest: str,
        author_subject: str,
        change_kind: str,
        target_tool_name: Optional[str],
        tool_target: str,
        request_fingerprint: str,
    ) -> tuple[ChangeSet, bool]:
        """Atomically record a UI-only saved stage with optimistic parent concurrency.

        Returns ``(change_set, created)``. Enforces under the store write fence that:
        - ``parent_change_set_id`` belongs to ``tenant_id``;
        - exact replays of ``idempotency_key`` (matching immutable request facts)
          return ``(existing, False)``, while mismatched replays raise
          ``IdempotencyReplayError``;
        - for new writes, ``parent`` still holds ``expected_parent_commit`` and
          ``expected_parent_row_version`` in ``STAGED`` or ``PUBLISHED`` state;
        - no other active (non-deleted/non-failed/non-superseded/non-rolled-back)
          UI-save child already exists for this parent, otherwise raises
          ``ChangeSetConflictError("stale_parent")``.
        """
        tenant_id = require_bounded(tenant_id, "tenant_id", 200)
        parent_change_set_id = require_uuid(parent_change_set_id)
        expected_parent_commit = require_sha(expected_parent_commit, 40, "expected_parent_commit")
        if expected_parent_row_version is not None and (
            type(expected_parent_row_version) is not int or expected_parent_row_version < 0
        ):
            raise ValueError("expected_parent_row_version must be a non-negative integer")
        change_set_id = require_uuid(change_set_id)
        idempotency_key = require_bounded(idempotency_key, "idempotency_key", 190)
        if not idempotency_key.startswith("ui-save:"):
            raise ValueError("ui-save idempotency_key must use the ui-save: namespace")
        base_commit = require_sha(base_commit, 40, "base_commit")
        staged_commit = require_sha(staged_commit, 40, "staged_commit")
        catalog_digest = require_sha(catalog_digest, 64, "catalog_digest")
        desired_platform_release = require_bounded(
            desired_platform_release, "desired_platform_release", 200
        )
        workspace_contract_digest = require_sha(
            workspace_contract_digest, 64, "workspace_contract_digest"
        )
        author_subject = require_bounded(author_subject, "author_subject", 300)
        request_fingerprint = require_sha(request_fingerprint, 64, "request_fingerprint")
        if change_kind not in {"create", "revise"}:
            raise ValueError("change_kind must be create or revise")
        if change_kind == "create":
            if target_tool_name is not None:
                raise ValueError("create change cannot bind a target tool")
        else:
            target_tool_name = require_bounded(target_tool_name or "", "target_tool_name", 64)
        if tool_target not in {"branch", "archicad", "revit"}:
            raise ValueError("tool_target must be a CAD package target")
        parent_marker = f"ui-save:{parent_change_set_id}:{expected_parent_commit}"
        replay_states = {
            ChangeState.STAGED,
            ChangeState.AWAITING_APPROVAL,
            ChangeState.APPROVED,
            ChangeState.PUBLISHING,
            ChangeState.PUBLISHED,
        }
        with self._transaction() as conn:
            parent = self._find_change_set(conn, tenant_id, parent_change_set_id)
            existing = conn.execute(
                "SELECT * FROM customization_change_sets WHERE tenant_id = ? AND idempotency_key = ?",
                (tenant_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                row = self._change_set(existing)
                # Compare immutable request facts only so retries stay idempotent across
                # later child lifecycle transitions or main-branch advances (L2).
                same_request = (
                    row.author_subject == author_subject
                    and row.tool_target == tool_target
                    and row.request_description == parent_marker
                    and row.request_fingerprint == request_fingerprint
                    and row.state in replay_states
                )
                if not same_request:
                    raise IdempotencyReplayError("idempotency key belongs to a different ui-save request")
                return row, False
            if (
                parent.staged_commit != expected_parent_commit
                or parent.state not in {ChangeState.STAGED, ChangeState.PUBLISHED}
                or (expected_parent_row_version is not None and parent.version != expected_parent_row_version)
            ):
                raise ChangeSetConflictError("stale_parent")
            superseding = conn.execute(
                "SELECT change_set_id FROM customization_change_sets "
                "WHERE tenant_id = ? AND request_description = ? "
                "AND idempotency_key LIKE ? AND request_fingerprint IS NOT NULL "
                "AND state NOT IN (?, ?, ?, ?, ?) AND idempotency_key != ? "
                "LIMIT 1",
                (
                    tenant_id,
                    parent_marker,
                    "ui-save:%",
                    ChangeState.REJECTED.value,
                    ChangeState.FAILED.value,
                    ChangeState.SUPERSEDED.value,
                    ChangeState.ROLLED_BACK.value,
                    ChangeState.CONFLICTED.value,
                    idempotency_key,
                ),
            ).fetchone()
            if superseding is not None:
                raise ChangeSetConflictError("stale_parent")
            conn.execute(
                "INSERT INTO customization_change_sets "
                "(change_set_id, tenant_id, idempotency_key, state, version, base_commit, "
                "desired_platform_release, workspace_contract_digest, author_subject, "
                "request_description, request_fingerprint, tool_target, change_kind, target_tool_name) "
                "VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    change_set_id,
                    tenant_id,
                    idempotency_key,
                    ChangeState.CREATED.value,
                    base_commit,
                    desired_platform_release,
                    workspace_contract_digest,
                    author_subject,
                    parent_marker,
                    request_fingerprint,
                    tool_target,
                    change_kind,
                    target_tool_name,
                ),
            )
            ui_save_audit = {
                "origin": "ui_save",
                "parent_change_set_id": parent_change_set_id,
                "parent_staged_commit": expected_parent_commit,
            }
            created = self._find_change_set(conn, tenant_id, change_set_id)
            self._append_audit(
                conn, created, None, ChangeState.CREATED, idempotency_key,
                review_fields=ui_save_audit,
            )
            staging = self._transition_row(
                conn,
                created,
                ChangeState.STAGING,
                created.version,
                f"staging:{idempotency_key}",
                expected_state=ChangeState.CREATED,
                audit_fields=ui_save_audit,
            )
            staged = self._transition_row(
                conn,
                staging,
                ChangeState.STAGED,
                staging.version,
                f"staged:{idempotency_key}",
                expected_state=ChangeState.STAGING,
                staged_commit=staged_commit,
                catalog_digest=catalog_digest,
                audit_fields=ui_save_audit,
            )
            conn.execute(
                "UPDATE customization_change_sets SET stage_lease_owner = NULL, "
                "stage_lease_expires_at = NULL, stage_phase = 'staged', "
                "stage_finished_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (tenant_id, change_set_id),
            )
            return self._find_change_set(conn, tenant_id, staged.change_set_id), True

    def publish(
        self,
        *,
        tenant_id: str,
        change_set_id: str,
        expected_version: int,
        idempotency_key: str,
        approver_subject: Optional[str] = None,
    ) -> EffectiveCatalog:
        """Publish a ``publishing`` row and its catalog pointer in one transaction."""
        with self._transaction() as conn:
            row = self._find_change_set(conn, tenant_id, change_set_id)
            if row.tool_target in ("archicad", "revit"):
                raise ChangeSetConflictError(f"{row.tool_target.title()} tools cannot be published")
            removal = conn.execute(
                "SELECT * FROM customization_removal_requests "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (tenant_id, change_set_id),
            ).fetchone()
            if removal is not None:
                current = self._effective_catalog(conn, tenant_id)
                expected = (
                    removal["predecessor_change_set_id"],
                    removal["predecessor_catalog_commit"],
                    removal["predecessor_catalog_digest"],
                    removal["predecessor_platform_release"],
                    removal["predecessor_workspace_contract_digest"],
                )
                observed = (
                    current.change_set_id, current.catalog_commit,
                    current.catalog_digest, current.effective_platform_release,
                    current.workspace_contract_digest,
                )
                if observed != expected:
                    raise ChangeSetConflictError(
                        "effective catalog changed before removal activation"
                    )
            published = self._transition_row(
                conn, row, ChangeState.PUBLISHED, expected_version, idempotency_key,
                approver_subject=approver_subject,
            )
            if not published.staged_commit or not published.catalog_digest:
                raise ChangeSetConflictError("a published change set requires a staged commit and catalog digest")
            conn.execute(
                "INSERT INTO effective_catalogs "
                "(tenant_id, change_set_id, catalog_commit, catalog_digest, "
                "effective_platform_release, workspace_contract_digest) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(tenant_id) DO UPDATE SET "
                "change_set_id=excluded.change_set_id, catalog_commit=excluded.catalog_commit, "
                "catalog_digest=excluded.catalog_digest, "
                "effective_platform_release=excluded.effective_platform_release, "
                "workspace_contract_digest=excluded.workspace_contract_digest, "
                "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now')",
                (tenant_id, published.change_set_id, published.staged_commit,
                 published.catalog_digest, published.desired_platform_release,
                 published.workspace_contract_digest),
            )
            return self._effective_catalog(conn, tenant_id)

    def publish_branch(
        self, *, tenant_id: str, change_set_id: str, expected_version: int,
        idempotency_key: str, approver_subject: str,
    ) -> ChangeSet:
        """Finish a dev publication without changing the effective catalog."""
        with self._transaction() as conn:
            row = self._find_change_set(conn, tenant_id, change_set_id)
            if row.tool_target != "branch":
                raise ChangeSetConflictError("branch publication requires a branch change set")
            if (not row.staged_commit or not row.catalog_digest
                    or not approver_subject or row.approver_subject != approver_subject):
                raise ChangeSetConflictError("branch publication requires its prepared approval")
            return self._transition_row(
                conn, row, ChangeState.PUBLISHED, expected_version, idempotency_key,
                expected_state=ChangeState.PUBLISHING, approver_subject=approver_subject,
            )

    def get_effective_catalog(self, *, tenant_id: str) -> EffectiveCatalog:
        self.initialize()
        with self._connection() as conn:
            return self._effective_catalog(conn, tenant_id)

    def bind_removal_request(
        self, *, tenant_id: str, change_set_id: str, target_tool_name: str,
        expected_catalog_digest: str,
    ) -> dict[str, str]:
        """Bind one exact removal to the current pointer before it can stage."""
        target_tool_name = require_bounded(target_tool_name, "target_tool_name", 64)
        expected_catalog_digest = require_sha(
            expected_catalog_digest, 64, "expected_catalog_digest"
        )
        with self._transaction() as conn:
            change = self._find_change_set(conn, tenant_id, change_set_id)
            current = self._effective_catalog(conn, tenant_id)
            if not hmac.compare_digest(current.catalog_digest, expected_catalog_digest):
                raise ChangeSetConflictError("effective catalog digest changed")
            if change.base_commit != current.catalog_commit:
                raise ChangeSetConflictError("removal base is not the effective catalog")
            values = {
                "tenant_id": tenant_id,
                "change_set_id": change_set_id,
                "target_tool_name": target_tool_name,
                "expected_catalog_digest": expected_catalog_digest,
                "predecessor_change_set_id": current.change_set_id,
                "predecessor_catalog_commit": current.catalog_commit,
                "predecessor_catalog_digest": current.catalog_digest,
                "predecessor_platform_release": current.effective_platform_release,
                "predecessor_workspace_contract_digest": current.workspace_contract_digest,
            }
            existing = conn.execute(
                "SELECT * FROM customization_removal_requests "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (tenant_id, change_set_id),
            ).fetchone()
            if existing is not None:
                if any(existing[key] != value for key, value in values.items()):
                    raise IdempotencyReplayError("removal request binding changed")
                return values
            conn.execute(
                "INSERT INTO customization_removal_requests "
                "(tenant_id, change_set_id, target_tool_name, expected_catalog_digest, "
                "predecessor_change_set_id, predecessor_catalog_commit, "
                "predecessor_catalog_digest, predecessor_platform_release, "
                "predecessor_workspace_contract_digest) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                tuple(values.values()),
            )
            return values

    def get_removal_request(
        self, *, tenant_id: str, change_set_id: str
    ) -> dict[str, str] | None:
        self.initialize()
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM customization_removal_requests "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (tenant_id, change_set_id),
            ).fetchone()
        return None if row is None else dict(row)

    def verify_removal_predecessor(
        self, *, tenant_id: str, change_set_id: str
    ) -> None:
        """Fail before external publish when the bound predecessor moved."""
        with self._transaction() as conn:
            removal = conn.execute(
                "SELECT * FROM customization_removal_requests "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (tenant_id, change_set_id),
            ).fetchone()
            if removal is None:
                return
            current = self._effective_catalog(conn, tenant_id)
            expected = (
                removal["predecessor_change_set_id"],
                removal["predecessor_catalog_commit"],
                removal["predecessor_catalog_digest"],
                removal["predecessor_platform_release"],
                removal["predecessor_workspace_contract_digest"],
            )
            observed = (
                current.change_set_id, current.catalog_commit,
                current.catalog_digest, current.effective_platform_release,
                current.workspace_contract_digest,
            )
            if observed != expected:
                raise ChangeSetConflictError(
                    "effective catalog changed before removal activation"
                )

    # The confirmation rows are deliberately owned by this same SQLite file as
    # state and audit. ``consume`` is a durable compare-and-set, not an
    # in-process lock, so a retry or a second worker cannot reuse approval.
    def put_confirmation(self, *, confirmation_id: str, payload: dict, signature: str) -> None:
        tenant_id = payload.get("tenant_id")
        change_set_id = payload.get("change_set_id")
        tenant_id = tenant_id if isinstance(tenant_id, str) else None
        change_set_id = change_set_id if isinstance(change_set_id, str) else None
        with self._transaction() as conn:
            try:
                conn.execute("INSERT INTO customization_confirmations "
                             "(confirmation_id, tenant_id, change_set_id, payload_json, signature) "
                             "VALUES (?, ?, ?, ?, ?)",
                             (confirmation_id, tenant_id, change_set_id,
                              json.dumps(payload, sort_keys=True, separators=(",", ":")), signature))
            except sqlite3.IntegrityError as exc:
                raise IdempotencyReplayError("confirmation already exists") from exc

    def get_confirmation(self, *, confirmation_id: str) -> dict | None:
        self.initialize()
        with self._connection() as conn:
            row = conn.execute("SELECT payload_json, signature, consumed FROM customization_confirmations "
                               "WHERE confirmation_id = ?", (confirmation_id,)).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, json.JSONDecodeError):
            return None
        return {"payload": payload, "signature": row["signature"], "consumed": bool(row["consumed"])}

    def consume_confirmation(self, *, confirmation_id: str, signature: str) -> bool:
        with self._transaction() as conn:
            result = conn.execute("UPDATE customization_confirmations SET consumed = 1 "
                                  "WHERE confirmation_id = ? AND signature = ? AND consumed = 0",
                                  (confirmation_id, signature))
            return result.rowcount == 1

    def find_unconsumed_confirmation(
        self, *, tenant_id: str, change_set_id: str
    ) -> dict | None:
        """Return an already-issued independent approval, never mint one."""
        self.initialize()
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT confirmation_id, payload_json, signature, consumed "
                "FROM customization_confirmations "
                "WHERE tenant_id = ? AND change_set_id = ? AND consumed = 0 "
                "ORDER BY created_at DESC, rowid DESC",
                (tenant_id, change_set_id),
            ).fetchall()
        now = datetime.now(timezone.utc)
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, json.JSONDecodeError):
                continue
            # Inline receipts belong to the review that records their decision.
            # An interrupted review's receipt must expire without being picked
            # up by a legacy publication continuation.
            if "approval_kind" in payload:
                continue
            expires_at = None
            if "expires_at" in payload:
                try:
                    expires_at = datetime.fromisoformat(
                        str(payload["expires_at"]).replace("Z", "+00:00")
                    )
                    if expires_at.tzinfo is None:
                        expires_at = expires_at.replace(tzinfo=timezone.utc)
                except (TypeError, ValueError):
                    continue
            if (payload.get("tenant_id"), payload.get("change_set_id")) != (
                tenant_id, change_set_id
            ) or (
                expires_at is not None
                and now >= expires_at.astimezone(timezone.utc)
            ):
                continue
            return {
                "confirmation_id": row["confirmation_id"],
                "payload": payload,
                "signature": row["signature"],
                "consumed": False,
            }
        return None

    def get_publication_request(self, *, tenant_id: str, change_set_id: str) -> dict | None:
        self.initialize()
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM customization_publication_requests WHERE tenant_id = ? AND change_set_id = ?",
                (tenant_id, change_set_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_review_decision(self, *, tenant_id: str, change_set_id: str, staged_commit: str) -> dict | None:
        self.initialize()
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM customization_review_decisions "
                "WHERE tenant_id = ? AND change_set_id = ? AND staged_commit = ?",
                (tenant_id, change_set_id, staged_commit),
            ).fetchone()
        if row is None:
            return None
        decision = dict(row)
        decision["change_set_id"] = str(decision["change_set_id"])
        if decision["confirmation_id"] is not None:
            decision["confirmation_id"] = str(decision["confirmation_id"])
        if isinstance(decision["decided_at"], datetime):
            decision["decided_at"] = decision["decided_at"].isoformat()
        return decision

    def record_review_decision(
        self, *, tenant_id: str, change_set_id: str, staged_commit: str, catalog_digest: str,
        decision: str, approval_kind: str, approver_subject: str, approver_role: str,
        comment: str | None, confirmation_id: str | None,
    ) -> str:
        with self._transaction() as conn:
            change = self._find_change_set(conn, tenant_id, change_set_id)
            expected = ChangeState.PUBLISHED if decision == "approve" else ChangeState.STAGED
            if (change.state, change.staged_commit, change.catalog_digest) != (expected, staged_commit, catalog_digest):
                raise ChangeSetConflictError("review target changed")
            if decision == "approve":
                published_receipt = conn.execute(
                    "SELECT 1 FROM customization_publication_requests p JOIN customization_confirmations c "
                    "ON p.confirmation_id = c.confirmation_id WHERE p.tenant_id = ? AND p.change_set_id = ? "
                    "AND p.confirmation_id = ? AND c.consumed = 1 AND p.status != 'denied'",
                    (tenant_id, change_set_id, confirmation_id),
                ).fetchone()
                if published_receipt is None or change.approver_subject != approver_subject:
                    raise ChangeSetConflictError("review confirmation did not publish this change")
            row = conn.execute(
                "INSERT INTO customization_review_decisions "
                "(tenant_id, change_set_id, staged_commit, catalog_digest, decision, approval_kind, "
                "approver_subject, approver_role, comment, confirmation_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (tenant_id, change_set_id, staged_commit) DO NOTHING "
                "RETURNING decided_at",
                (tenant_id, change_set_id, staged_commit, catalog_digest, decision, approval_kind,
                 approver_subject, approver_role, comment, confirmation_id),
            ).fetchone()
            if row is None:
                raise IdempotencyReplayError("review already decided")
            conn.execute(
                "UPDATE customization_publication_requests SET review_details_json = NULL "
                "WHERE tenant_id = ? AND change_set_id = ? AND review_details_json IS NOT NULL",
                (tenant_id, change_set_id),
            )
            self._append_audit(
                conn, replace(change, approver_subject=approver_subject), change.state, change.state,
                f"review:{change_set_id}:{staged_commit}", "review_decided",
                review_fields={"event": "review_decided", "decision": decision, "approval_kind": approval_kind,
                               "approver_role": approver_role, "comment_len": len(comment or "")},
            )
            timestamp = row["decided_at"]
            return timestamp.isoformat() if isinstance(timestamp, datetime) else timestamp

    def get_or_create_publication_request(
        self, *, tenant_id: str, change_set_id: str
    ) -> dict:
        """Durably record one publication continuation per tenant change set."""
        tenant_id = require_bounded(tenant_id, "tenant_id", 200)
        change_set_id = require_uuid(change_set_id)
        with self._transaction() as conn:
            self._find_change_set(conn, tenant_id, change_set_id)
            conn.execute(
                "INSERT OR IGNORE INTO customization_publication_requests "
                "(tenant_id, change_set_id) VALUES (?, ?)",
                (tenant_id, change_set_id),
            )
            row = conn.execute(
                "SELECT tenant_id, change_set_id, confirmation_id, status, reason_code, "
                "created_at, updated_at "
                "FROM customization_publication_requests "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (tenant_id, change_set_id),
            ).fetchone()
            return dict(row)

    def bind_publication_confirmation(
        self, *, tenant_id: str, change_set_id: str, confirmation_id: str,
        review_comment: str | None = None,
    ) -> dict:
        """Bind an already-issued exact approval to the durable continuation."""
        tenant_id = require_bounded(tenant_id, "tenant_id", 200)
        change_set_id = require_uuid(change_set_id)
        confirmation_id = require_bounded(
            confirmation_id, "confirmation_id", 200
        )

        with self._transaction() as conn:
            change = self._find_change_set(conn, tenant_id, change_set_id)
            request = conn.execute(
                "SELECT * FROM customization_publication_requests "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (tenant_id, change_set_id),
            ).fetchone()
            if request is None:
                raise ChangeSetNotFoundError("publication request was not found")
            # A review may have denied the continuation since the publisher
            # first read it. Never replace that denial with a fresh receipt.
            if request["status"] == "denied":
                return dict(request)
            if (
                request["confirmation_id"] != confirmation_id
                and change.state is not ChangeState.STAGED
            ):
                raise ChangeSetConflictError(
                    "publication request is bound to another confirmation"
                )
            confirmation = conn.execute(
                "SELECT 1 FROM customization_confirmations "
                "WHERE confirmation_id = ? AND tenant_id = ? AND change_set_id = ?",
                (confirmation_id, tenant_id, change_set_id),
            ).fetchone()
            if confirmation is None:
                raise ChangeSetConflictError(
                    "confirmation is not bound to this publication request"
                )
            conn.execute(
                "UPDATE customization_publication_requests "
                "SET confirmation_id = ?, status = 'awaiting_approval', reason_code = NULL, review_details_json = ?, "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (confirmation_id, json.dumps({"comment": review_comment}) if review_comment is not None else None,
                 tenant_id, change_set_id),
            )
            row = conn.execute(
                "SELECT tenant_id, change_set_id, confirmation_id, status, reason_code, "
                "created_at, updated_at "
                "FROM customization_publication_requests "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (tenant_id, change_set_id),
            ).fetchone()
            return dict(row)

    def deny_publication_request(
        self, *, tenant_id: str, change_set_id: str, reason_code: str, review_details: dict | None = None,
    ) -> dict:
        """Deny one continuation while leaving its staged change reusable."""
        tenant_id = require_bounded(tenant_id, "tenant_id", 200)
        change_set_id = require_uuid(change_set_id)
        reason_code = require_bounded(reason_code, "reason_code", 200)
        with self._transaction() as conn:
            change = self._find_change_set(conn, tenant_id, change_set_id)
            if change.state is not ChangeState.STAGED:
                raise ChangeSetConflictError("change set is no longer staged for denial")
            request = conn.execute(
                "SELECT * FROM customization_publication_requests WHERE tenant_id = ? AND change_set_id = ?",
                (tenant_id, change_set_id),
            ).fetchone()
            if request is not None and request["status"] == "denied":
                return dict(request)
            conn.execute(
                "UPDATE customization_confirmations SET consumed = 1 "
                "WHERE tenant_id = ? AND change_set_id = ? AND consumed = 0",
                (tenant_id, change_set_id),
            )
            result = conn.execute(
                "UPDATE customization_publication_requests "
                "SET status = 'denied', reason_code = ?, review_details_json = ?, "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (reason_code, json.dumps(review_details) if review_details is not None else None, tenant_id, change_set_id),
            )
            if result.rowcount != 1:
                raise ChangeSetNotFoundError("publication request was not found")
            row = conn.execute(
                "SELECT * FROM customization_publication_requests "
                "WHERE tenant_id = ? AND change_set_id = ?",
                (tenant_id, change_set_id),
            ).fetchone()
            return dict(row)

    def prepare_publish(
        self,
        *,
        tenant_id: str,
        change_set_id: str,
        confirmation_id: str,
        confirmation_signature: str,
        approver_subject: str,
        idempotency_key: str,
        require_bound_confirmation: bool = False,
    ) -> ChangeSet:
        """Consume approval and advance to ``publishing`` in one transaction."""
        with self._transaction() as conn:
            row = self._find_change_set(conn, tenant_id, change_set_id)
            if row.state is ChangeState.PUBLISHING:
                confirmation = conn.execute(
                    "SELECT consumed, signature FROM customization_confirmations "
                    "WHERE confirmation_id = ?",
                    (confirmation_id,),
                ).fetchone()
                replay = conn.execute(
                    "SELECT 1 FROM customization_audit_events "
                    "WHERE tenant_id = ? AND change_set_id = ? AND idempotency_key = ? "
                    "AND next_state = ?",
                    (tenant_id, change_set_id, f"publishing:{idempotency_key}",
                     ChangeState.PUBLISHING.value),
                ).fetchone()
                if (confirmation is not None and confirmation["consumed"] == 1
                        and hmac.compare_digest(confirmation["signature"], confirmation_signature)
                        and row.approver_subject == approver_subject
                        and replay is not None):
                    return row
                raise ChangeSetConflictError("publishing state does not match this confirmation")
            if row.state is not ChangeState.STAGED:
                raise ChangeSetConflictError("change set is not ready for approval")
            other_publish = conn.execute(
                "SELECT change_set_id FROM customization_change_sets "
                "WHERE tenant_id = ? AND state = ? AND change_set_id != ? LIMIT 1",
                (tenant_id, ChangeState.PUBLISHING.value, change_set_id),
            ).fetchone()
            if other_publish is not None:
                raise ChangeSetConflictError(
                    "another publish for this tenant requires recovery first"
                )
            consumed = conn.execute(
                "UPDATE customization_confirmations SET consumed = 1 "
                "WHERE confirmation_id = ? AND signature = ? AND consumed = 0 RETURNING payload_json",
                (confirmation_id, confirmation_signature),
            ).fetchone()
            if consumed is None:
                raise IdempotencyReplayError("confirmation was already consumed")
            payload = json.loads(consumed["payload_json"])
            if require_bound_confirmation or "approval_kind" in payload:
                bound = conn.execute(
                    "SELECT 1 FROM customization_publication_requests WHERE tenant_id = ? AND change_set_id = ? "
                    "AND confirmation_id = ? AND status != 'denied'",
                    (tenant_id, change_set_id, confirmation_id),
                ).fetchone()
                if bound is None:
                    raise ChangeSetConflictError("publication confirmation no longer bound")
            allow_self_approval = False
            if approver_subject == row.author_subject:
                # Read the exact receipt consumed by this CAS. A caller cannot
                # opt the state machine out of independent approval with a flag.
                allow_self_approval = (
                    payload.get("approval_kind") == "self"
                    and payload.get("approver_role") in ("owner", "reviewer")
                    and payload.get("tenant_id") == tenant_id
                    and payload.get("change_set_id") == change_set_id
                    and payload.get("approver_subject") == payload.get("author_subject") == approver_subject
                )
            awaiting = self._transition_row(
                conn, row, ChangeState.AWAITING_APPROVAL, row.version,
                f"awaiting:{idempotency_key}", expected_state=ChangeState.STAGED,
            )
            approved = self._transition_row(
                conn, awaiting, ChangeState.APPROVED, awaiting.version,
                f"approved:{idempotency_key}",
                expected_state=ChangeState.AWAITING_APPROVAL,
                approver_subject=approver_subject,
                allow_self_approval=allow_self_approval,
            )
            return self._transition_row(
                conn, approved, ChangeState.PUBLISHING, approved.version,
                f"publishing:{idempotency_key}", expected_state=ChangeState.APPROVED,
            )

    def supersede_publish(
        self,
        *,
        tenant_id: str,
        change_set_id: str,
        expected_version: int,
        idempotency_key: str,
        reason_code: str,
    ) -> ChangeSet:
        """End a ``publishing`` row the harness refused for good, in one audited CAS.

        Terminal, so the tenant's single-PUBLISHING slot is freed for the next
        change. The confirmation stays consumed: the loser's approval was spent on
        an attempt, never reusable authority. A replay of the same key returns the
        superseded row; any other state or version fails closed.
        """
        with self._transaction() as conn:
            row = self._find_change_set(conn, tenant_id, change_set_id)
            return self._transition_row(
                conn, row, ChangeState.SUPERSEDED, expected_version,
                f"superseded:{idempotency_key}",
                expected_state=ChangeState.PUBLISHING, reason_code=reason_code,
            )

    @staticmethod
    def _catalog_snapshot(conn: sqlite3.Connection) -> tuple[list[dict], str]:
        rows = conn.execute(
            "SELECT tenant_id, change_set_id, catalog_commit, catalog_digest, "
            "effective_platform_release, workspace_contract_digest "
            "FROM effective_catalogs ORDER BY tenant_id"
        ).fetchall()
        payload = [dict(row) for row in rows]
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return payload, hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @staticmethod
    def _deployment_audit(
        conn: sqlite3.Connection, *, snapshot_id: str, action: str,
        result: str, idempotency_key: str,
    ) -> str:
        old = conn.execute(
            "SELECT audit_id, snapshot_id, action, result "
            "FROM customization_deployment_audit WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if old is not None:
            if (old["snapshot_id"], old["action"], old["result"]) != (
                snapshot_id, action, result
            ):
                raise IdempotencyReplayError(
                    "deployment audit idempotency key belongs to another action"
                )
            return old["audit_id"]
        audit_id = str(uuid4())
        conn.execute(
            "INSERT INTO customization_deployment_audit "
            "(audit_id, snapshot_id, action, result, idempotency_key) "
            "VALUES (?, ?, ?, ?, ?)",
            (audit_id, snapshot_id, action, result, idempotency_key),
        )
        return audit_id

    def capture_deployment_snapshot(
        self, *, platform_release: str, idempotency_key: str
    ) -> dict:
        """Atomically capture every tenant's effective catalog pointer."""
        with self._transaction() as conn:
            old = conn.execute(
                "SELECT * FROM customization_deployment_snapshots "
                "WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if old is not None:
                snapshot = dict(old)
            else:
                payload, digest = self._catalog_snapshot(conn)
                snapshot_id = str(uuid4())
                conn.execute(
                    "INSERT INTO customization_deployment_snapshots "
                    "(snapshot_id, payload_json, effective_catalog_digest, "
                    "platform_release, idempotency_key) VALUES (?, ?, ?, ?, ?)",
                    (snapshot_id, json.dumps(payload, sort_keys=True, separators=(",", ":")),
                     digest, platform_release, idempotency_key),
                )
                snapshot = dict(conn.execute(
                    "SELECT * FROM customization_deployment_snapshots "
                    "WHERE snapshot_id = ?", (snapshot_id,)
                ).fetchone())
            snapshot["audit_id"] = self._deployment_audit(
                conn, snapshot_id=snapshot["snapshot_id"], action="snapshot",
                result="ok", idempotency_key=f"audit:{idempotency_key}",
            )
            return snapshot

    def get_deployment_snapshot(self, *, snapshot_id: str) -> dict:
        self.initialize()
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM customization_deployment_snapshots WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()
        if row is None:
            raise ChangeSetNotFoundError("deployment snapshot was not found")
        result = dict(row)
        result["payload"] = json.loads(result.pop("payload_json"))
        return result

    def effective_catalog_snapshot(self) -> dict:
        self.initialize()
        with self._connection() as conn:
            payload, digest = self._catalog_snapshot(conn)
        return {"catalogs": payload, "digest": digest}

    def verify_deployment_snapshot(
        self, *, snapshot_id: str, action: str, idempotency_key: str
    ) -> dict:
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM customization_deployment_snapshots WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()
            if row is None:
                raise ChangeSetNotFoundError("deployment snapshot was not found")
            _, digest = self._catalog_snapshot(conn)
            ok = hmac.compare_digest(digest, row["effective_catalog_digest"])
            audit_id = self._deployment_audit(
                conn, snapshot_id=snapshot_id, action=action,
                result="ok" if ok else "failed", idempotency_key=idempotency_key,
            )
            return {
                "snapshot_id": snapshot_id,
                "effective_catalog_digest": digest,
                "expected_effective_catalog_digest": row["effective_catalog_digest"],
                "verified": ok,
                "audit_id": audit_id,
            }

    def restore_deployment_snapshot(
        self, *, snapshot_id: str, idempotency_key: str
    ) -> dict:
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM customization_deployment_snapshots WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()
            if row is None:
                raise ChangeSetNotFoundError("deployment snapshot was not found")
            payload = json.loads(row["payload_json"])
            conn.execute("DELETE FROM effective_catalogs")
            for item in payload:
                conn.execute(
                    "INSERT INTO effective_catalogs "
                    "(tenant_id, change_set_id, catalog_commit, catalog_digest, "
                    "effective_platform_release, workspace_contract_digest) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (item["tenant_id"], item["change_set_id"], item["catalog_commit"],
                     item["catalog_digest"], item["effective_platform_release"],
                     item["workspace_contract_digest"]),
                )
            _, digest = self._catalog_snapshot(conn)
            if not hmac.compare_digest(digest, row["effective_catalog_digest"]):
                raise ChangeSetConflictError("restored catalog digest does not match snapshot")
            audit_id = self._deployment_audit(
                conn, snapshot_id=snapshot_id, action="restore", result="ok",
                idempotency_key=idempotency_key,
            )
            return {
                "snapshot_id": snapshot_id,
                "effective_catalog_digest": digest,
                "platform_release": row["platform_release"],
                "audit_id": audit_id,
            }

    # Keys a rebased create's PUBLISHED audit payload carries: the commit main
    # holds (the staged addition replayed onto a later catalog) and its registry digest.
    PUBLISHED_COMMIT_KEY = "published_commit"
    PUBLISHED_DIGEST_KEY = "published_catalog_digest"

    @classmethod
    def _published_pin_in(cls, conn: Any, tenant_id: str, change_set_id: str) -> Optional[tuple[str, str]]:
        """(commit, digest) recorded for a rebased publication; None when the staged commit was published.

        Fails closed (ChangeSetConflictError) on an unreadable or half-recorded pin.
        """
        row = conn.execute(
            "SELECT payload_json FROM customization_audit_events "
            "WHERE tenant_id = ? AND change_set_id = ? AND next_state = ? "
            "ORDER BY created_at DESC, event_id DESC LIMIT 1",
            (tenant_id, change_set_id, ChangeState.PUBLISHED.value),
        ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError) as exc:
            raise ChangeSetConflictError("published audit payload is unreadable") from exc
        if not isinstance(payload, dict):
            raise ChangeSetConflictError("published audit payload is unreadable")
        commit = payload.get(cls.PUBLISHED_COMMIT_KEY)
        digest = payload.get(cls.PUBLISHED_DIGEST_KEY)
        if commit is None and digest is None:
            return None
        try:
            return require_sha(commit, 40, "published_commit"), require_sha(digest, 64, "published_catalog_digest")
        except ValueError as exc:
            raise ChangeSetConflictError("published pin record is malformed") from exc

    def get_published_pin(self, *, tenant_id: str, change_set_id: str) -> Optional[tuple[str, str]]:
        """The recorded rebased publication of one change, or None (see _published_pin_in)."""
        with self._connection() as conn:
            return self._published_pin_in(conn, tenant_id, change_set_id)

    def restore_effective_catalog(self, *, tenant_id: str, target_change_set_id: str,
                                  prior_change_set_id: str, idempotency_key: str,
                                  expected_catalog_commit: Optional[str] = None) -> EffectiveCatalog:
        """Restore a published pin and append one idempotent rollback audit.

        A create published by replay onto a later catalog restores the commit main
        held (its recorded published pin), never its pre-rebase staged commit, so
        the tools published before it stay in the catalog. expected_catalog_commit,
        when given, must name the commit restored (the caller verified it).
        """
        with self._transaction() as conn:
            existing = conn.execute("SELECT * FROM customization_audit_events WHERE tenant_id = ? AND idempotency_key = ?",
                                    (tenant_id, idempotency_key)).fetchone()
            if existing is not None:
                event = event_from_row(existing)
                if event.next_state is ChangeState.ROLLED_BACK:
                    return self._effective_catalog(conn, tenant_id)
                raise IdempotencyReplayError("idempotency key belongs to a different transition")
            target = self._find_change_set(conn, tenant_id, target_change_set_id)
            if target.state is not ChangeState.PUBLISHED or not target.staged_commit or not target.catalog_digest:
                raise ChangeSetConflictError("rollback target must be published")
            published = self._published_pin_in(conn, tenant_id, target.change_set_id)
            commit, digest = published if published is not None else (target.staged_commit, target.catalog_digest)
            if expected_catalog_commit is not None and expected_catalog_commit != commit:
                raise ChangeSetConflictError("rollback target pin changed")
            prior = self._find_change_set(conn, tenant_id, prior_change_set_id)
            conn.execute("INSERT INTO effective_catalogs "
                         "(tenant_id, change_set_id, catalog_commit, catalog_digest, effective_platform_release, workspace_contract_digest) "
                         "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(tenant_id) DO UPDATE SET "
                         "change_set_id=excluded.change_set_id, catalog_commit=excluded.catalog_commit, "
                         "catalog_digest=excluded.catalog_digest, effective_platform_release=excluded.effective_platform_release, "
                         "workspace_contract_digest=excluded.workspace_contract_digest, "
                         "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now')",
                         (tenant_id, target.change_set_id, commit, digest,
                          target.desired_platform_release, target.workspace_contract_digest))
            self._append_audit(conn, prior, prior.state, ChangeState.ROLLED_BACK, idempotency_key,
                               reason_code="effective_catalog_restored")
            return self._effective_catalog(conn, tenant_id)

    def recovery_candidates(self, *, tenant_id: Optional[str] = None) -> list[ChangeSet]:
        """Return rows interrupted between reserve/stage or publish completion."""
        self.initialize()
        with self._connection() as conn:
            if tenant_id is None:
                rows = conn.execute(
                    "SELECT * FROM customization_change_sets WHERE state IN (?, ?) "
                    "ORDER BY created_at, change_set_id",
                    (ChangeState.STAGING.value, ChangeState.PUBLISHING.value),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM customization_change_sets WHERE tenant_id = ? AND state IN (?, ?) "
                    "ORDER BY created_at, change_set_id",
                    (tenant_id, ChangeState.STAGING.value, ChangeState.PUBLISHING.value),
                ).fetchall()
            return [self._change_set(row) for row in rows]

    def audit_events(self, *, tenant_id: str, change_set_id: Optional[str] = None) -> list[AuditEvent]:
        self.initialize()
        with self._connection() as conn:
            if change_set_id:
                rows = conn.execute(
                    "SELECT * FROM customization_audit_events WHERE tenant_id = ? AND change_set_id = ? "
                    "ORDER BY created_at, event_id", (tenant_id, change_set_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM customization_audit_events WHERE tenant_id = ? ORDER BY created_at, event_id",
                    (tenant_id,),
                ).fetchall()
            return [event_from_row(row) for row in rows]

    def _transition(self, **kwargs: object) -> ChangeSet:
        with self._transaction() as conn:
            row = self._find_change_set(conn, str(kwargs["tenant_id"]), str(kwargs["change_set_id"]))
            return self._transition_row(
                conn, row, ChangeState(kwargs["next_state"]), int(kwargs["expected_version"]),
                str(kwargs["idempotency_key"]),
                expected_state=(ChangeState(kwargs["expected_state"])
                                if kwargs.get("expected_state") is not None else None),
                approver_subject=kwargs.get("approver_subject") or None,
                reason_code=kwargs.get("reason_code") or None,
            )

    def _transition_row(
        self, conn: sqlite3.Connection, row: ChangeSet, next_state: ChangeState,
        expected_version: int, idempotency_key: str, *, expected_state: Optional[ChangeState] = None,
        approver_subject: Optional[str] = None,
        reason_code: Optional[str] = None, staged_commit: Optional[str] = None,
        catalog_digest: Optional[str] = None,
        allow_self_approval: bool = False,
        audit_fields: Optional[dict[str, Any]] = None,
    ) -> ChangeSet:
        idempotency_key = require_bounded(idempotency_key, "idempotency_key", 200)
        if reason_code is not None:
            reason_code = require_bounded(reason_code, "reason_code", 200)
        existing_event = conn.execute(
            "SELECT * FROM customization_audit_events WHERE tenant_id = ? AND idempotency_key = ?",
            (row.tenant_id, idempotency_key),
        ).fetchone()
        if existing_event is not None:
            event = event_from_row(existing_event)
            if event.change_set_id == row.change_set_id and event.next_state == next_state:
                return self._find_change_set(conn, row.tenant_id, row.change_set_id)
            raise IdempotencyReplayError("idempotency key belongs to a different transition")
        if row.version != expected_version:
            raise ChangeSetConflictError("change set version does not match expected_version")
        if expected_state is not None and row.state != expected_state:
            raise ChangeSetConflictError("change set state does not match expected_state")
        permitted = _NEXT.get(row.state, set())
        may_end = next_state in TERMINAL_STATES and next_state != ChangeState.ROLLED_BACK
        if next_state not in permitted and not (row.state not in TERMINAL_STATES and may_end):
            raise InvalidTransitionError(f"cannot transition from {row.state.value} to {next_state.value}")
        if next_state == ChangeState.APPROVED and not approver_subject:
            raise ValueError("approver_subject is required for approval")
        if approver_subject is not None:
            approver_subject = require_bounded(approver_subject, "approver_subject", 300)
        if next_state == ChangeState.APPROVED and approver_subject == row.author_subject and not allow_self_approval:
            raise ChangeSetConflictError("author and approver subjects must differ")
        updated = conn.execute(
            "UPDATE customization_change_sets SET state = ?, version = version + 1, "
            "staged_commit = COALESCE(?, staged_commit), catalog_digest = COALESCE(?, catalog_digest), "
            "approver_subject = COALESCE(?, approver_subject), "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
            "WHERE change_set_id = ? AND tenant_id = ? AND version = ?",
            (next_state.value, staged_commit, catalog_digest, approver_subject,
             row.change_set_id, row.tenant_id, expected_version),
        )
        if updated.rowcount != 1:
            raise ChangeSetConflictError("change set was changed by another writer")
        result = self._find_change_set(conn, row.tenant_id, row.change_set_id)
        self._append_audit(
            conn, result, row.state, next_state, idempotency_key, reason_code,
            review_fields=audit_fields,
        )
        return result

    def _append_audit(
        self, conn: sqlite3.Connection, row: ChangeSet, prior_state: Optional[ChangeState],
        next_state: ChangeState, idempotency_key: str, reason_code: Optional[str] = None,
        *, review_fields: dict | None = None,
    ) -> None:
        event_id = str(uuid4())
        audit_result = (
            "denied" if next_state is ChangeState.REJECTED
            else "failed" if next_state in {
                ChangeState.CONFLICTED, ChangeState.FAILED, ChangeState.SUPERSEDED,
            }
            else "ok"
        )
        event = AuditEvent(
            event_id=event_id, ts="", tenant_id=row.tenant_id, change_set_id=row.change_set_id,
            prior_state=prior_state, next_state=next_state, author_subject=row.author_subject,
            approver_subject=row.approver_subject, base_commit=row.base_commit,
            staged_commit=row.staged_commit, catalog_digest=row.catalog_digest,
            platform_release=row.desired_platform_release,
            workspace_contract_digest=row.workspace_contract_digest,
            idempotency_key=idempotency_key, result=audit_result, reason_code=reason_code,
        )
        conn.execute(
            "INSERT INTO customization_audit_events "
            "(event_id, tenant_id, change_set_id, prior_state, next_state, author_subject, "
            "approver_subject, base_commit, staged_commit, catalog_digest, platform_release, "
            "workspace_contract_digest, idempotency_key, result, reason_code, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (event_id, row.tenant_id, row.change_set_id,
             prior_state.value if prior_state else None, next_state.value,
             row.author_subject, row.approver_subject, row.base_commit, row.staged_commit,
             row.catalog_digest, row.desired_platform_release, row.workspace_contract_digest,
             idempotency_key, audit_result, reason_code, "{}"),
        )
        timestamp = conn.execute(
            "SELECT created_at FROM customization_audit_events WHERE event_id = ?", (event_id,)
        ).fetchone()["created_at"]
        payload = audit_payload(AuditEvent(
            event_id=event.event_id, ts=timestamp, tenant_id=event.tenant_id,
            change_set_id=event.change_set_id, prior_state=event.prior_state,
            next_state=event.next_state, author_subject=event.author_subject,
            approver_subject=event.approver_subject, base_commit=event.base_commit,
            staged_commit=event.staged_commit, catalog_digest=event.catalog_digest,
            platform_release=event.platform_release,
            workspace_contract_digest=event.workspace_contract_digest,
            idempotency_key=event.idempotency_key, result=event.result,
            reason_code=event.reason_code,
        ))
        if review_fields:
            payload.update(review_fields)
        conn.execute(
            "UPDATE customization_audit_events SET payload_json = ? WHERE event_id = ?",
            (json.dumps(payload, sort_keys=True), event_id),
        )

    def _find_change_set(self, conn: sqlite3.Connection, tenant_id: str, change_set_id: str) -> ChangeSet:
        row = conn.execute(
            "SELECT * FROM customization_change_sets WHERE tenant_id = ? AND change_set_id = ?",
            (tenant_id, change_set_id),
        ).fetchone()
        if row is None:
            raise ChangeSetNotFoundError("change set was not found")
        return self._change_set(row)

    @staticmethod
    def _change_set(row: sqlite3.Row) -> ChangeSet:
        return ChangeSet(
            change_set_id=row["change_set_id"], tenant_id=row["tenant_id"],
            idempotency_key=row["idempotency_key"], state=ChangeState(row["state"]),
            version=row["version"], base_commit=row["base_commit"],
            staged_commit=row["staged_commit"], catalog_digest=row["catalog_digest"],
            desired_platform_release=row["desired_platform_release"],
            workspace_contract_digest=row["workspace_contract_digest"],
            author_subject=row["author_subject"], approver_subject=row["approver_subject"],
            created_at=row["created_at"], updated_at=row["updated_at"],
            change_kind=row["change_kind"], target_tool_name=row["target_tool_name"],
            tool_target=row["tool_target"] if "tool_target" in row.keys() else None,
            plan_json=row["plan_json"], plan_digest=row["plan_digest"],
            plan_confirmation_id=row["plan_confirmation_id"],
            compile_summary_json=row["compile_summary_json"],
            request_description=row["request_description"],
            request_fingerprint=row["request_fingerprint"],
            authority_session_id=row["authority_session_id"],
            authority_turn_id=row["authority_turn_id"],
            stage_attempt=row["stage_attempt"],
            stage_lease_owner=row["stage_lease_owner"],
            stage_lease_expires_at=row["stage_lease_expires_at"],
            stage_heartbeat_at=row["stage_heartbeat_at"],
            stage_next_attempt_at=row["stage_next_attempt_at"],
            stage_error_code=row["stage_error_code"],
            stage_error_message=row["stage_error_message"],
            stage_error_retryable=bool(row["stage_error_retryable"]),
            stage_phase=row["stage_phase"],
            stage_started_at=row["stage_started_at"],
            stage_finished_at=row["stage_finished_at"],
            request_graph_input=row["request_graph_input"],
            base_catalog_change_set_id=row["base_catalog_change_set_id"],
            catalog_record_fields_json=(
                canonicalize_catalog_record_fields(
                    parse_catalog_record_fields_json(row["catalog_record_fields_json"])
                ) if row["catalog_record_fields_json"] is not None else None
            ),
        )

    @staticmethod
    def _effective_catalog(conn: sqlite3.Connection, tenant_id: str) -> EffectiveCatalog:
        row = conn.execute("SELECT * FROM effective_catalogs WHERE tenant_id = ?", (tenant_id,)).fetchone()
        if row is None:
            raise ChangeSetNotFoundError("effective catalog was not found")
        return EffectiveCatalog(
            tenant_id=row["tenant_id"], change_set_id=row["change_set_id"],
            catalog_commit=row["catalog_commit"], catalog_digest=row["catalog_digest"],
            effective_platform_release=row["effective_platform_release"],
            workspace_contract_digest=row["workspace_contract_digest"], updated_at=row["updated_at"],
        )
