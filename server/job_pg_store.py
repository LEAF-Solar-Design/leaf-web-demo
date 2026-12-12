"""PostgreSQL authority for the application async-job delivery spine."""
from __future__ import annotations

import json
import math
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple


REQUIRED_COLUMNS = {
    "job_id", "tenant_id", "tool", "params_json", "dwg", "status",
    "created_at", "updated_at", "execution_json", "attempt", "lease_owner",
    "lease_expires_at", "terminal_fingerprint", "submission_fingerprint",
}


def _db():
    import importlib.util
    import sys
    from pathlib import Path

    loaded = sys.modules.get("leaf_platform")
    if loaded is None:
        root = Path(__file__).resolve().parent.parent
        package = root / "platform"
        spec = importlib.util.spec_from_file_location(
            "leaf_platform", package / "__init__.py",
            submodule_search_locations=[str(package)],
        )
        if spec is None or spec.loader is None:
            raise RuntimeError("could not load the Leaf platform database package")
        loaded = importlib.util.module_from_spec(spec)
        sys.modules["leaf_platform"] = loaded
        spec.loader.exec_module(loaded)
    from leaf_platform import db
    return db


def _json(value: Any) -> Any:
    if value is None or isinstance(value, (dict, list, int, float, bool)):
        return value
    return json.loads(value)


def _record(row: Dict[str, Any]) -> Dict[str, Any]:
    rec = {
        "job_id": row["job_id"],
        "tenant_id": row["tenant_id"],
        "tool": row["tool"],
        "params": _json(row["params_json"]) or {},
        "dwg": row["dwg"],
        "status": row["status"],
        "progress": row["progress"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "updated_at": row["updated_at"],
        "finished_at": row["finished_at"],
        "elapsed_ms": row["elapsed_ms"],
        "result": _json(row["result_json"]),
        "error": _json(row["error_json"]),
        "attempt": int(row["attempt"] or 0),
        "lease": (
            {
                "owner": row["lease_owner"],
                "expires_at": row["lease_expires_at"],
                "heartbeat_at": row["heartbeat_at"],
            }
            if row["lease_owner"] else None
        ),
        "provenance": _json(row["provenance_json"]),
        "org_id": row["org_id"],
        "project_id": row["project_id"],
        "authority_mode": row["authority_mode"],
        "idempotency_key": row["idempotency_key"],
        "dwg_version": row["dwg_version"],
    }
    from campaign_capability_job import record_context
    capability = record_context(_json(row.get("execution_json")) or {}, rec)
    if capability is not None:
        rec["capability_provenance"] = capability
    from campaign_transform_job import record_context as completion_record_context
    completion = completion_record_context(_json(row.get("execution_json")) or {}, rec)
    if completion is not None:
        rec["completion_provenance"] = completion
    from native_preview_job import record_context as native_record_context
    native = native_record_context(_json(row.get("execution_json")) or {}, rec)
    if native is not None:
        rec["native_preview"] = native
    from lab_corpus_executor import record_context as corpus_record_context
    corpus = corpus_record_context(_json(row.get("execution_json")) or {}, rec)
    if corpus is not None:
        rec["lab_corpus"] = corpus
    return rec


class PostgresJobStore:
    def transition_integration(self, job_id, tenant, execution, worker, approval, now, cap):
        with _db().transaction() as conn:
            if worker:
                return conn.execute(
                    "UPDATE async_jobs SET status='approval_required',progress='approval_required',"
                    "execution_json=%s::jsonb,lease_owner=NULL,lease_expires_at=NULL,heartbeat_at=NULL,"
                    "updated_at=%s WHERE job_id=%s AND tenant_id=%s AND status='running' "
                    "AND lease_owner=%s AND lease_expires_at>%s AND progress<>'closed'",
                    (json.dumps(execution), now, job_id, tenant, worker, now)).rowcount == 1
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('leaf-job-inflight:' || %s))",
                         (tenant,))
            return conn.execute(
                "UPDATE async_jobs SET status='submitted',progress='queued',attempt=0,"
                "execution_json=%s::jsonb,updated_at=%s WHERE job_id=%s AND tenant_id=%s "
                "AND status='approval_required' "
                "AND execution_json #>> '{integration,pending,approval_id}' = %s "
                "AND (SELECT count(*) FROM async_jobs WHERE tenant_id=%s "
                "AND status IN ('submitted','running')) < %s",
                (json.dumps(execution), now, job_id, tenant, approval, tenant, cap)).rowcount == 1

    def linked_capability_job(self, canonical_id: str, tenant_id: str):
        """Resolve mirror linkage from stored rows, never a client spine selector."""
        try:
            job_uuid = uuid.UUID(str(canonical_id))
        except (ValueError, TypeError, AttributeError):
            return None
        with _db().cursor() as cur:
            cur.execute(
                "SELECT a.* FROM jobs j JOIN async_jobs a ON a.job_id = j.spine_ref "
                "WHERE j.job_id = %s AND a.tenant_id = %s "
                "AND (a.execution_json ? 'capability_provenance' OR a.execution_json ? 'completion_provenance')",
                (job_uuid, tenant_id),
            )
            row = cur.fetchone()
        return _record(row) if row is not None else None

    def ensure_ready(self) -> None:
        db = _db()
        with db.cursor() as cur:
            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'async_jobs'"
            )
            found = {row["column_name"] for row in cur.fetchall()}
            cur.execute(
                "SELECT to_regclass('async_job_terminal_conflicts') AS conflicts"
            )
            conflicts = cur.fetchone()
        missing = REQUIRED_COLUMNS - found
        if missing or not conflicts or conflicts["conflicts"] is None:
            detail = ", ".join(sorted(missing)) if missing else "terminal conflict table"
            raise RuntimeError(
                "PostgreSQL async job schema is unavailable; apply "
                "0011_jobs_callbacks.sql (missing: " + detail + ")"
            )

    def submit(self, row: Dict[str, Any], *, max_inflight: int) -> Tuple[str, bool]:
        db = _db()
        with db.transaction() as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext('leaf-job-inflight:' || %s))",
                (row["tenant_id"],),
            )
            if row["project_id"] is not None and row["idempotency_key"] is not None:
                existing = conn.execute(
                    "SELECT job_id, submission_fingerprint FROM async_jobs "
                    "WHERE tenant_id = %s AND project_id = %s AND idempotency_key = %s "
                    "FOR UPDATE",
                    (row["tenant_id"], row["project_id"], row["idempotency_key"]),
                ).fetchone()
                if existing is not None:
                    if existing["submission_fingerprint"] != row["submission_fingerprint"]:
                        raise ValueError(
                            "idempotency key already exists with different run input")
                    return str(existing["job_id"]), False
            in_flight = int(conn.execute(
                "SELECT count(*) AS count FROM async_jobs WHERE tenant_id = %s "
                "AND status IN ('submitted','running')",
                (row["tenant_id"],),
            ).fetchone()["count"])
            if in_flight >= max_inflight:
                from jobs import TenantInflightCapExceeded
                raise TenantInflightCapExceeded(row["tenant_id"], max_inflight, in_flight)
            inserted = conn.execute(
                """
                INSERT INTO async_jobs
                  (job_id, tenant_id, tool, params_json, dwg, status, progress,
                   created_at, updated_at, execution_json, org_id, project_id,
                   authority_mode, idempotency_key, submission_fingerprint, dwg_version)
                VALUES
                  (%(job_id)s, %(tenant_id)s, %(tool)s, %(params)s::jsonb, %(dwg)s,
                   'submitted', 'queued', %(created_at)s, %(created_at)s,
                   %(execution)s::jsonb, %(org_id)s, %(project_id)s,
                   %(authority_mode)s, %(idempotency_key)s,
                   %(submission_fingerprint)s, %(dwg_version)s)
                ON CONFLICT (tenant_id, project_id, idempotency_key)
                  WHERE project_id IS NOT NULL AND idempotency_key IS NOT NULL
                DO NOTHING
                RETURNING job_id
                """,
                row,
            ).fetchone()
            if inserted is not None:
                return str(inserted["job_id"]), True
            existing = conn.execute(
                "SELECT job_id, submission_fingerprint FROM async_jobs "
                "WHERE tenant_id = %s AND project_id = %s AND idempotency_key = %s",
                (row["tenant_id"], row["project_id"], row["idempotency_key"]),
            ).fetchone()
            if (
                existing is None
                or existing["submission_fingerprint"] != row["submission_fingerprint"]
            ):
                raise ValueError("idempotency key already exists with different run input")
            return str(existing["job_id"]), False

    def get(self, job_id: str) -> Optional[Dict[str, Any]]:
        db = _db()
        with db.cursor() as cur:
            cur.execute("SELECT * FROM async_jobs WHERE job_id = %s", (job_id,))
            row = cur.fetchone()
        return _record(row) if row else None

    def bind_aps_workitem(
        self, job_id: str, attempt: int, worker_id: str, workitem_id: str,
    ) -> bool:
        """Dispatch prerequisite: bind once, only by the current live owner."""
        if type(attempt) is not int or attempt < 1:
            raise ValueError("wrong_attempt")
        if type(workitem_id) is not str or not workitem_id.strip() or len(workitem_id) > 512:
            raise ValueError("invalid APS WorkItem identity")
        with _db().transaction() as conn:
            row = conn.execute(
                "UPDATE async_jobs SET aps_workitem_id = %s, aps_workitem_attempt = %s "
                "WHERE job_id = %s AND attempt = %s AND status = 'running' "
                "AND progress <> 'closed' AND lease_owner = %s "
                "AND lease_expires_at > EXTRACT(EPOCH FROM clock_timestamp()) "
                "AND (aps_workitem_attempt IS DISTINCT FROM attempt OR aps_workitem_id = %s) "
                "RETURNING job_id",
                (workitem_id, attempt, job_id, attempt, worker_id, workitem_id),
            ).fetchone()
        return row is not None

    def aps_completion_context(self, job_id: str) -> Optional[Dict[str, Any]]:
        with _db().cursor() as cur:
            cur.execute(
                "SELECT job_id, attempt, aps_workitem_id AS workitem_id, "
                "aps_workitem_attempt AS workitem_attempt, lease_expires_at "
                "FROM async_jobs WHERE job_id = %s", (job_id,),
            )
            return cur.fetchone()

    def read_aps_completion(self, job_id: str, attempt: int) -> Optional[Dict[str, Any]]:
        with _db().cursor() as cur:
            cur.execute(
                "SELECT * FROM aps_completion_receipts WHERE job_id = %s AND attempt = %s",
                (job_id, attempt),
            )
            row = cur.fetchone()
        if row is not None:
            row = dict(row)
            row["body"] = bytes(row["body"])
        return row

    def reserve_aps_completion(
        self, job_id: str, attempt: int, workitem_id: str, envelope: Any,
    ) -> Dict[str, Any]:
        """Serialize with reclaim/close/terminalization; never replace a receipt.

        Recovery may outlive the lease, but cannot retarget a newer attempt.
        Envelope comparison/signature verification belongs to the adapter.
        """
        with _db().transaction() as conn:
            row = conn.execute(
                "SELECT * FROM async_jobs WHERE job_id = %s FOR UPDATE", (job_id,),
            ).fetchone()
            if row is None:
                raise ValueError("missing_job")
            if type(attempt) is not int or attempt < 1 or row["attempt"] != attempt:
                raise ValueError("wrong_attempt")
            if row["aps_workitem_attempt"] != attempt or row["aps_workitem_id"] != workitem_id:
                raise ValueError("wrong_workitem")
            existing = conn.execute(
                "SELECT * FROM aps_completion_receipts WHERE job_id = %s AND attempt = %s",
                (job_id, attempt),
            ).fetchone()
            if existing is not None:
                return {**existing, "body": bytes(existing["body"])}
            if row["status"] != "running" or row["progress"] == "closed":
                raise ValueError("not_running")
            clock = conn.execute(
                "SELECT EXTRACT(EPOCH FROM clock_timestamp()) AS now",
            ).fetchone()["now"]
            expiry = row["lease_expires_at"]
            if not row["lease_owner"] or expiry is None or not math.isfinite(expiry) or expiry <= clock:
                raise ValueError("expired_lease")
            payload = json.loads(envelope.body)
            if (payload.get("job_id") != job_id or type(payload.get("attempt")) is not int
                    or payload["attempt"] != attempt or payload.get("workitem_id") != workitem_id):
                raise ValueError("bad_completion_guard")
            saved = conn.execute(
                "INSERT INTO aps_completion_receipts "
                "(job_id, attempt, workitem_id, body, timestamp, nonce, signature) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING *",
                (job_id, attempt, workitem_id, envelope.body, envelope.timestamp,
                 envelope.nonce, envelope.signature),
            ).fetchone()
            return {**saved, "body": bytes(saved["body"])}

    def record_first_delivery(self, job_id: str, now: float) -> Optional[float]:
        """Atomically stamp a terminal job once across application processes."""
        db = _db()
        with db.transaction() as conn:
            conn.execute(
                "UPDATE async_jobs SET provenance_json = "
                "COALESCE(provenance_json, '{}'::jsonb) || "
                "jsonb_build_object('client_delivered_at', %s::float8) "
                "WHERE job_id = %s AND status IN ('complete','failed') "
                "AND NOT (COALESCE(provenance_json, '{}'::jsonb) ? 'client_delivered_at')",
                (now, job_id),
            )
            row = conn.execute(
                "SELECT provenance_json FROM async_jobs "
                "WHERE job_id = %s AND status IN ('complete','failed')", (job_id,),
            ).fetchone()
            return ((_json(row["provenance_json"]) or {}).get("client_delivered_at")
                    if row is not None else None)

    def list(self, tenant_id: Optional[str], limit: int) -> List[Dict[str, Any]]:
        db = _db()
        with db.cursor() as cur:
            if tenant_id:
                cur.execute(
                    "SELECT * FROM async_jobs WHERE tenant_id = %s "
                    "ORDER BY created_at DESC LIMIT %s",
                    (tenant_id, limit),
                )
            else:
                cur.execute(
                    "SELECT * FROM async_jobs ORDER BY created_at DESC LIMIT %s",
                    (limit,),
                )
            rows = cur.fetchall()
        return [_record(row) for row in rows]

    def native_remote_candidates(self, binding: Dict[str, str], now: float,
                                 max_attempts: int) -> List[Dict[str, Any]]:
        """Bounded exact-scope discovery only; claim() remains the atomic owner."""
        with _db().cursor() as cur:
            cur.execute(
                "SELECT * FROM async_jobs WHERE tenant_id = %s AND org_id = %s "
                "AND project_id = %s AND tool = 'internal.native-preview' "
                "AND execution_json->'native_preview'->>'schema' = 'leaf.native-preview-job.v2' "
                "AND execution_json->'native_preview'->>'dispatch_kind' = 'remote-worker' "
                "AND execution_json->'native_preview'->'worker_binding' = %s::jsonb "
                "AND attempt < %s AND (started_at IS NULL OR started_at + "
                "(execution_json->'native_preview'->>'budget_s')::double precision > %s) "
                "AND progress <> 'closed' AND (status = 'submitted' OR "
                "(status = 'running' AND lease_expires_at <= %s)) "
                "ORDER BY created_at, job_id LIMIT 32",
                (binding['org_id'], binding['org_id'], binding['project_id'], json.dumps(binding),
                 max_attempts, now, now),
            )
            return [_record(row) for row in cur.fetchall()]

    def claim(
        self, job_id: str, worker_id: str, stamp: float, expires: float,
        max_attempts: int,
    ) -> Optional[int]:
        db = _db()
        with db.transaction() as conn:
            row = conn.execute(
                """
                UPDATE async_jobs
                SET status = 'running', progress = 'running',
                    started_at = COALESCE(started_at, %s), updated_at = %s,
                    attempt = attempt + 1, lease_owner = %s,
                    lease_expires_at = %s, heartbeat_at = %s
                WHERE job_id = %s
                  AND progress <> 'closed'
                  AND (status = 'submitted' OR
                       (status = 'running' AND
                        (lease_expires_at IS NULL OR lease_expires_at <= %s)))
                  AND attempt < %s
                RETURNING attempt
                """,
                (stamp, stamp, worker_id, expires, stamp, job_id, stamp, max_attempts),
            ).fetchone()
        return int(row["attempt"]) if row else None

    def heartbeat(
        self, job_id: str, worker_id: str, now: float, expires: float,
        progress: Optional[str], *, attempt: Optional[int] = None,
    ) -> bool:
        db = _db()
        with db.transaction() as conn:
            row = conn.execute(
                """
                UPDATE async_jobs
                SET updated_at = %s, lease_expires_at = %s, heartbeat_at = %s,
                    progress = COALESCE(%s, progress)
                WHERE job_id = %s AND status = 'running'
                  AND lease_owner = %s AND lease_expires_at >= %s
                  AND (%s::integer IS NULL OR
                       (progress <> 'closed' AND attempt = %s
                        AND lease_expires_at > EXTRACT(EPOCH FROM clock_timestamp())
                        AND %s > EXTRACT(EPOCH FROM clock_timestamp())))
                RETURNING job_id
                """,
                (now, expires, now, progress, job_id, worker_id, now, attempt, attempt, expires),
            ).fetchone()
        return row is not None

    def release_for_retry(
        self, job_id: str, worker_id: str, attempt: int, now: float,
        error: Dict[str, Any], provenance: Dict[str, Any],
    ) -> bool:
        """Release only the current live attempt back to the submitted queue."""
        db = _db()
        with db.transaction() as conn:
            row = conn.execute(
                """
                UPDATE async_jobs
                SET status = 'submitted', progress = 'retrying', updated_at = %s,
                    error_json = %s::jsonb, provenance_json = %s::jsonb,
                    lease_owner = NULL, lease_expires_at = NULL, heartbeat_at = NULL
                WHERE job_id = %s AND status = 'running' AND attempt = %s
                  AND lease_owner = %s AND lease_expires_at >= %s
                  AND progress <> 'closed'
                RETURNING job_id
                """,
                (
                    now, json.dumps(error), json.dumps(provenance), job_id,
                    attempt, worker_id, now,
                ),
            ).fetchone()
        return row is not None

    def durable_context(self, job_id: str) -> Optional[Dict[str, Any]]:
        db = _db()
        with db.cursor() as cur:
            cur.execute(
                "SELECT attempt, execution_json, params_json, tenant_id, org_id, project_id, tool "
                "FROM async_jobs WHERE job_id = %s",
                (job_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return {"attempt": int(row["attempt"] or 0), "execution": _json(row["execution_json"]) or {},
                "params": _json(row.get("params_json")) or {},
                **{key: row[key] for key in ("tenant_id", "org_id", "project_id", "tool")}}

    def event_context(self, job_id: str) -> Optional[Dict[str, Any]]:
        """Identity/attribution fields for the terminal product event (P2
        telemetry). Read-only, one row; the caller treats any failure as
        best-effort absence."""
        db = _db()
        with db.cursor() as cur:
            cur.execute(
                "SELECT tenant_id, tool, elapsed_ms FROM async_jobs WHERE job_id = %s",
                (job_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return {
            "tenant_id": row["tenant_id"],
            "tool": row["tool"],
            "elapsed_ms": row["elapsed_ms"],
        }

    def expire_native_remote(self, job_id: str, expected_attempt: int) -> str:
        """Reaper-only settlement; worker completion keeps its live deadline gate."""
        import native_preview_job as native
        from jobs import ErrorCode, error_obj, _terminal_fingerprint

        with _db().transaction() as conn:
            row = conn.execute(
                "SELECT * FROM async_jobs WHERE job_id = %s FOR UPDATE", (job_id,),
            ).fetchone()
            if row is None:
                return "missing"
            if (row['status'] not in {'submitted', 'running'}
                    or row['progress'] == 'closed'
                    or int(row['attempt'] or 0) != expected_attempt):
                return "not_owner"
            try:
                context = native.record_context(_json(row['execution_json']), row)
            except (KeyError, TypeError, ValueError):
                return "not_owner"
            start = row['started_at']
            if (context is None or context['schema'] != native.REMOTE_SCHEMA
                    or type(start) not in (int, float) or not math.isfinite(start)):
                return "not_owner"
            # Read the database clock after acquiring the lock. Neither a stale
            # caller timestamp nor a new environment budget can authorize expiry.
            now = conn.execute(
                "SELECT EXTRACT(EPOCH FROM clock_timestamp())::double precision AS now",
            ).fetchone()['now']
            if now < start + context['budget_s']:
                return "not_owner"
            error = error_obj(ErrorCode.TIMEOUT, "native preview execution budget expired", False)
            provenance = {'attempt': expected_attempt, 'execution_path': 'native-worker'}
            fingerprint = _terminal_fingerprint('failed', None, error, provenance)
            conn.execute(
                "UPDATE async_jobs SET status = 'failed', progress = 'error', "
                "updated_at = %s, finished_at = %s, elapsed_ms = %s, "
                "result_json = NULL, error_json = %s::jsonb, provenance_json = %s::jsonb, "
                "terminal_fingerprint = %s, lease_owner = NULL, lease_expires_at = NULL "
                "WHERE job_id = %s",
                (now, now, int((now - start) * 1000), json.dumps(error),
                 json.dumps(provenance), fingerprint, job_id),
            )
            import platform_link
            platform_link.terminal_in_transaction(conn, job_id, 'failed', None, error)
            return "applied"

    def complete(
        self, job_id: str, durable_attempt: int, status: str, result: Any,
        error: Any, provenance: Any, fingerprint: str, worker_id: Optional[str],
        now: float, *, allow_closed: bool = False, deadline: Optional[float] = None,
    ) -> str:
        db = _db()
        with db.transaction() as conn:
            row = conn.execute(
                """
                UPDATE async_jobs
                SET status = %(status)s,
                    progress = CASE WHEN %(status)s = 'complete' THEN 'done' ELSE 'error' END,
                    updated_at = %(now)s, finished_at = %(now)s,
                    elapsed_ms = CAST((%(now)s - COALESCE(started_at, %(now)s)) * 1000 AS BIGINT),
                    result_json = %(result)s::jsonb, error_json = %(error)s::jsonb,
                    provenance_json = %(provenance)s::jsonb,
                    terminal_fingerprint = %(fingerprint)s,
                    lease_owner = NULL, lease_expires_at = NULL
                WHERE job_id = %(job_id)s AND attempt = %(attempt)s
                  AND status IN ('submitted','running')
                  AND (%(allow_closed)s OR progress <> 'closed')
                  AND (%(deadline)s::double precision IS NULL OR
                       (EXTRACT(EPOCH FROM clock_timestamp()) < %(deadline)s AND
                        lease_expires_at > EXTRACT(EPOCH FROM clock_timestamp())))
                  AND (%(worker_id)s::text IS NULL OR
                       (lease_owner = %(worker_id)s AND lease_expires_at >= %(now)s))
                RETURNING job_id
                """,
                {
                    "status": status, "now": now,
                    "result": json.dumps(result) if result is not None else None,
                    "error": json.dumps(error) if error is not None else None,
                    "provenance": (
                        json.dumps(provenance) if provenance is not None else None),
                    "fingerprint": fingerprint, "job_id": job_id,
                    "attempt": durable_attempt, "worker_id": worker_id,
                    "allow_closed": allow_closed,
                    "deadline": deadline,
                },
            ).fetchone()
            if row is not None:
                # The linked platform Job is synced HERE, on this same connection, so
                # the authority row and its mirror commit or roll back together. Doing
                # it after this transaction closed is what left a caller polling a
                # nonterminal platform Job forever when the mirror write failed.
                import platform_link  # noqa: PLC0415  (late: avoids an import cycle)
                platform_link.terminal_in_transaction(
                    conn, job_id, status, result, error)
                return "applied"
            current = conn.execute(
                "SELECT status, terminal_fingerprint FROM async_jobs WHERE job_id = %s "
                "FOR UPDATE",
                (job_id,),
            ).fetchone()
            if current is None:
                return "missing"
            if current["status"] not in {"complete", "failed"}:
                return "not_owner"
            if current["terminal_fingerprint"] == fingerprint:
                return "duplicate"
            conflict = {
                "status": status, "result": result, "error": error,
                "provenance": provenance, "received_at": now,
            }
            conn.execute(
                "INSERT INTO async_job_terminal_conflicts "
                "(job_id, fingerprint, evidence_json, received_at) "
                "VALUES (%s, %s, %s::jsonb, %s) ON CONFLICT DO NOTHING",
                (job_id, fingerprint, json.dumps(conflict), now),
            )
            conn.execute(
                "UPDATE async_jobs SET terminal_conflict_json = %s::jsonb, updated_at = %s "
                "WHERE job_id = %s",
                (json.dumps(conflict), now, job_id),
            )
            return "conflict"

    def execution(self, job_id: str) -> Optional[Dict[str, Any]]:
        context = self.durable_context(job_id)
        return context["execution"] if context else None

    def reclaimable(self, stale_before: float, closed: str, now: float) -> List[Dict[str, Any]]:
        db = _db()
        with db.cursor() as cur:
            cur.execute(
                "SELECT job_id, progress FROM async_jobs "
                "WHERE status IN ('submitted','running') AND "
                "(updated_at < %s OR progress = %s OR "
                "(lease_expires_at IS NOT NULL AND lease_expires_at < %s) OR "
                "(tool = 'internal.native-preview' AND started_at IS NOT NULL "
                "AND execution_json->'native_preview'->>'schema' = 'leaf.native-preview-job.v2' "
                "AND execution_json->'native_preview'->>'dispatch_kind' = 'remote-worker' "
                "AND started_at::numeric + CASE WHEN "
                "jsonb_typeof(execution_json->'native_preview'->'budget_s') = 'number' "
                "THEN (execution_json->'native_preview'->>'budget_s')::numeric END <= %s))",
                (stale_before, closed, now, now),
            )
            return list(cur.fetchall())

    def mark_closed(self, job_id: str, closed: str, now: float) -> bool:
        db = _db()
        with db.transaction() as conn:
            row = conn.execute(
                "UPDATE async_jobs SET progress = %s, updated_at = %s, "
                "lease_owner = NULL, lease_expires_at = NULL, heartbeat_at = NULL "
                "WHERE job_id = %s AND status IN ('submitted','running') "
                "RETURNING job_id",
                (closed, now, job_id),
            ).fetchone()
        return row is not None

    def close_tenant(self, tenant_id: str, closed: str, now: float) -> int:
        db = _db()
        with db.transaction() as conn:
            rows = conn.execute(
                "UPDATE async_jobs SET progress = %s, updated_at = %s, "
                "lease_owner = NULL, lease_expires_at = NULL, heartbeat_at = NULL "
                "WHERE tenant_id = %s AND status IN ('submitted','running') "
                "RETURNING job_id",
                (closed, now, tenant_id),
            ).fetchall()
        return len(rows)

    def orphan_leases(
        self, stale_before: float, closed: str, tenant_id: Optional[str],
    ) -> List[Dict[str, Any]]:
        db = _db()
        with db.cursor() as cur:
            cur.execute(
                "SELECT job_id, tenant_id, progress FROM async_jobs "
                "WHERE status IN ('submitted','running') "
                "AND (updated_at < %(stale)s OR progress = %(closed)s) "
                "AND (%(tenant)s IS NULL OR tenant_id = %(tenant)s)",
                {"stale": stale_before, "closed": closed, "tenant": tenant_id},
            )
            return list(cur.fetchall())

    def submitted_ids(self) -> List[str]:
        db = _db()
        with db.cursor() as cur:
            cur.execute("SELECT job_id FROM async_jobs WHERE status = 'submitted'")
            return [str(row["job_id"]) for row in cur.fetchall()]


class PostgresCallbackReplayStore:
    def ensure_ready(self) -> None:
        db = _db()
        with db.cursor() as cur:
            cur.execute("SELECT to_regclass('callback_consumed_nonces') AS table_name")
            row = cur.fetchone()
        if not row or row["table_name"] is None:
            raise RuntimeError(
                "PostgreSQL callback replay schema is unavailable; apply "
                "0011_jobs_callbacks.sql"
            )

    def consume(self, job_id: str, nonce: str, expires_at: float, now: float) -> bool:
        db = _db()
        with db.transaction() as conn:
            conn.execute(
                "DELETE FROM callback_consumed_nonces WHERE expires_at < %s", (now,))
            row = conn.execute(
                "INSERT INTO callback_consumed_nonces "
                "(job_id, nonce, expires_at, consumed_at) VALUES (%s,%s,%s,%s) "
                "ON CONFLICT (job_id, nonce) DO NOTHING RETURNING nonce",
                (job_id, nonce, expires_at, now),
            ).fetchone()
        return row is not None
