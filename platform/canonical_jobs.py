"""Durable PostgreSQL lease/attempt worker and atomic solve completion."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from psycopg.types.json import Jsonb

from . import entitlements
from .db import connection
from .models import canonical_hash, new_uuid
from .store import _insert_outbox

_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_TERMINAL = {"succeeded", "failed", "cancelled"}
_SNAPSHOT_KINDS = ("catalog", "standards", "ahj")
PROJECT_GRAPH_JOB_SCHEMA = "leaf.solar-project-graph-job.v1"
PROJECT_READ_JOB_SCHEMA = "leaf.project-read-job.v1"


def _is_project_graph_job(row):
    context = row.get("execution_context")
    return isinstance(context, dict) and context.get("schema") == PROJECT_GRAPH_JOB_SCHEMA


def _now(value: Optional[datetime]) -> datetime:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError("worker timestamps must be timezone-aware")
    return current


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _fingerprint(domain: str, value: Any) -> str:
    return hashlib.sha256((domain + "\x00" + _canonical_json(value)).encode("utf-8")).hexdigest()


def _json_value(value: Any) -> Any:
    if isinstance(value, (datetime,)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def _record(row: Any) -> Dict[str, Any]:
    if row is None:
        return None
    return {key: _json_value(value) for key, value in dict(row).items()}


def _job_columns() -> str:
    return (
        "job_id, project_id, org_id, request_tenant_id, kind, tool_name, status, params, "
        "result, error, input_version_id, output_version_id, attempt, max_attempts, "
        "lease_owner, lease_expires_at, heartbeat_at, provenance, terminal_fingerprint, "
        "terminal_conflict, execution_context, created_at, updated_at, started_at, finished_at"
    )


def reserve_project_read_job(org_id, project_id, request_tenant_id, tool_name, params,
                             idempotency_key, *, input_version_id, execution_context, conn):
    """Reserve an inline read inside its caller's transaction, never a queued worker job."""
    from .project_graph_store import _ids
    _ids(org_id, project_id, input_version_id)
    if (not isinstance(idempotency_key, str) or not idempotency_key.strip()
            or len(idempotency_key) > 255):
        raise ValueError("Idempotency-Key is required for project-scoped reads")
    if (not request_tenant_id or not isinstance(tool_name, str) or not tool_name
            or not isinstance(params, dict)
            or execution_context.get("schema") != PROJECT_READ_JOB_SCHEMA):
        raise ValueError("invalid project read submission")
    fingerprint = _fingerprint("canonical-project-read", {
        "org_id": str(org_id), "project_id": str(project_id),
        "request_tenant_id": str(request_tenant_id), "tool_name": tool_name,
        "params": params, "input_version_id": str(input_version_id),
        "execution_context": execution_context,
    })
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (job_id, org_id, project_id, request_tenant_id, kind, "
            "tool_name, params, input_version_id, idempotency_key, submission_fingerprint, "
            "execution_context, status, attempt, max_attempts, started_at) "
            "VALUES (%(job)s, %(org)s, %(project)s, %(tenant)s, 'run', %(tool)s, "
            "%(params)s, %(input)s, %(key)s, %(fingerprint)s, %(context)s, 'running', 1, 1, "
            "clock_timestamp()) ON CONFLICT (org_id, project_id, idempotency_key) "
            "WHERE idempotency_key IS NOT NULL DO NOTHING RETURNING *",
            {"job": new_uuid(), "org": org_id, "project": project_id,
             "tenant": str(request_tenant_id), "tool": tool_name, "params": Jsonb(params),
             "input": input_version_id, "key": idempotency_key,
             "fingerprint": fingerprint, "context": Jsonb(execution_context)})
        row = cur.fetchone()
        if row is not None:
            return _record(row), True
        # A concurrent insert's unique-key wait finishes only after its transaction settles.
        cur.execute(
            "SELECT * FROM jobs WHERE org_id=%(org)s AND project_id=%(project)s "
            "AND idempotency_key=%(key)s FOR UPDATE",
            {"org": org_id, "project": project_id, "key": idempotency_key})
        row = cur.fetchone()
    if (row is None or row.get("deleted_at") is not None
            or row.get("submission_fingerprint") != fingerprint
            or row.get("request_tenant_id") != str(request_tenant_id)
            or row.get("status") not in {"succeeded", "failed"}):
        raise ValueError("idempotency key already exists with different or incomplete read input")
    return _record(row), False


def reserve_video_decode_job(org_id, project_id, request_tenant_id, *, execution_context, conn=None):
    """Commit a fresh, single-attempt decoder handoff in a short transaction."""
    if conn is None:
        with connection() as owned:
            return reserve_video_decode_job(org_id, project_id, request_tenant_id,
                                            execution_context=execution_context, conn=owned)
    if (execution_context.get("schema") != "leaf.video-decode-job.v1"
            or execution_context.get("identity", {}).get("tenant_id") != str(request_tenant_id)
            or execution_context["identity"].get("project_id") != str(project_id)):
        raise ValueError("invalid video decode submission")
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (job_id, org_id, project_id, request_tenant_id, kind, "
            "tool_name, status, attempt, max_attempts, execution_context) "
            "VALUES (%(job)s, %(org)s, %(project)s, %(tenant)s, 'run', 'video-decode', "
            "'queued', 0, 1, %(context)s) RETURNING *",
            {"job": new_uuid(), "org": org_id, "project": project_id,
             "tenant": str(request_tenant_id), "context": Jsonb(execution_context)})
        return _record(cur.fetchone())


def abandon_video_decode_job(job_id, request_tenant_id, *, conn=None):
    """Cancel only this tenant's unclaimed decoder handoff; never interrupt a worker."""
    if conn is None:
        with connection() as owned:
            return abandon_video_decode_job(job_id, request_tenant_id, conn=owned)
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE jobs SET status='cancelled', finished_at=clock_timestamp(), "
            "updated_at=clock_timestamp() WHERE job_id=%(job)s "
            "AND request_tenant_id=%(tenant)s AND kind='run' AND tool_name='video-decode' "
            "AND status='queued' RETURNING job_id",
            {"job": job_id, "tenant": str(request_tenant_id)})
        return cur.fetchone() is not None


def finish_project_read_job(job, result, *, conn):
    """Complete the actual reserved row before the enclosing transaction can commit."""
    context = job["execution_context"]
    binding = {key: context[key] for key in (
        "organization_id", "project_id", "drawing_id", "input_version_id", "intake_sha256")}
    if (context.get("schema") != PROJECT_READ_JOB_SCHEMA
            or result.get("project_context") != binding or type(result.get("ok")) is not bool):
        raise ValueError("invalid project read completion")
    status = "succeeded" if result["ok"] else "failed"
    fingerprint = _fingerprint("canonical-project-read-terminal", {"status": status, "result": result})
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE jobs SET status=%(status)s, result=%(result)s, error=%(error)s, "
            "terminal_fingerprint=%(fingerprint)s, finished_at=clock_timestamp(), "
            "updated_at=clock_timestamp() WHERE job_id=%(job)s AND org_id=%(org)s "
            "AND project_id=%(project)s AND request_tenant_id=%(tenant)s "
            "AND status='running' AND kind='run' AND deleted_at IS NULL RETURNING *",
            {"status": status, "result": Jsonb(result),
             "error": Jsonb(result.get("error")) if not result["ok"] else None,
             "fingerprint": fingerprint, "job": job["job_id"], "org": job["org_id"],
             "project": job["project_id"], "tenant": job["request_tenant_id"]})
        row = cur.fetchone()
    if row is None:
        raise ValueError("project read completion lost its reserved job")
    return _record(row)


def _resolve_snapshot_pins(cur: Any, channel: str = "local-candidate") -> Dict[str, Dict[str, str]]:
    cur.execute(
        "SELECT s.snapshot_kind, s.snapshot_id, s.content_sha256, s.source_sha256, "
        "s.review_state FROM snapshot_channels c JOIN platform_snapshots s "
        "ON s.snapshot_id = c.snapshot_id AND s.snapshot_kind = c.snapshot_kind "
        "WHERE c.channel = %(channel)s ORDER BY s.snapshot_kind", {"channel": channel})
    pins = {
        row["snapshot_kind"]: {
            "snapshot_id": str(row["snapshot_id"]),
            "content_sha256": row["content_sha256"],
            "source_sha256": row["source_sha256"],
            "review_state": row["review_state"],
        }
        for row in cur.fetchall()
    }
    missing = set(_SNAPSHOT_KINDS) - set(pins)
    if missing:
        raise ValueError(f"snapshot channel {channel!r} is missing {sorted(missing)}")
    return pins


def submit_solve_job(org_id: uuid.UUID, project_id: uuid.UUID, request_tenant_id: str,
                     tool_name: str, params: Dict[str, Any], idempotency_key: Optional[str], *,
                     input_version_id: Optional[uuid.UUID] = None,
                     max_attempts: int = 3) -> Dict[str, Any]:
    if not request_tenant_id or not tool_name:
        raise ValueError("request tenant and tool name are required")
    if not idempotency_key:
        raise ValueError("Idempotency-Key is required for project-scoped runs")
    if not isinstance(params, dict):
        raise ValueError("job params must be an object")
    if not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or max_attempts < 1:
        raise ValueError("max_attempts must be a positive integer")
    submission = {
        "orgId": str(org_id), "projectId": str(project_id),
        "requestTenantId": str(request_tenant_id), "toolName": tool_name,
        "params": params, "inputVersionId": str(input_version_id) if input_version_id else None,
        "maxAttempts": max_attempts,
    }
    fingerprint = _fingerprint("canonical-job-submission", submission)

    # IDEMPOTENT REPLAY FIRST: an already-accepted key returns its original
    # job even if the org's tier has since been downgraded — the job exists;
    # denying the lookup would only break client retry semantics, never
    # un-create it. Entitlement gates NEW submissions only. (The identical
    # in-transaction lookup below still covers the two-concurrent-submits
    # race on the same key.)
    if idempotency_key:
        with connection() as conn:
            with conn.cursor() as cur:
                replay = _existing_by_idempotency_key(cur, org_id, project_id, idempotency_key)
                if replay is not None:
                    if replay["submission_fingerprint"] != fingerprint:
                        raise ValueError("idempotency key already exists with different run input")
                    return _record(replay)

    # ENTITLEMENT (P1 floor): the STORED org's tier/status decides, here at the
    # single choke point every canonical submission crosses (the POST /api/run
    # spine path included) — the request-side JWT/demo tier gate upstream is not
    # this check and cannot substitute for it. Fail closed; the denial carries
    # the documented HTTP envelope up through the typed exception. The evaluated
    # tier is PINNED into the INSERT below so a concurrent downgrade between
    # this read and the insert cannot slip a job through (TOCTOU guard).
    denial, org = entitlements.stored_job_entitlement_verdict(org_id, "solve")
    if denial is not None:
        raise entitlements.EntitlementDenied(denial)
    pinned_tier = org.tier if org is not None else None

    with connection() as conn:
        with conn.cursor() as cur:
            snapshot_pins = _resolve_snapshot_pins(cur)
            execution_context = {
                "authority_mode": "postgres_canonical",
                "execution_path": "local",
                "snapshot_channel": "local-candidate",
                "snapshot_pins": snapshot_pins,
                "capability_state": "connected_degraded",
            }
            cur.execute(
                "INSERT INTO jobs (job_id, project_id, org_id, request_tenant_id, kind, "
                "tool_name, status, params, input_version_id, idempotency_key, "
                "submission_fingerprint, execution_context, max_attempts) "
                "SELECT %(job_id)s, p.project_id, p.org_id, %(tenant)s, 'solve', %(tool)s, "
                "'queued', %(params)s, %(input_version_id)s, %(key)s, %(fingerprint)s, "
                "%(execution)s, %(max_attempts)s FROM projects p "
                "WHERE p.org_id = %(org_id)s AND p.project_id = %(project_id)s "
                "AND p.deleted_at IS NULL AND p.status = 'active' "
                "AND (%(input_version_id)s::uuid IS NULL OR EXISTS (SELECT 1 FROM drawing_versions dv "
                "WHERE dv.org_id = p.org_id AND dv.project_id = p.project_id "
                "AND dv.version_id = %(input_version_id)s AND dv.deleted_at IS NULL)) "
                "AND COALESCE((SELECT authority_mode FROM live_project_authority_modes "
                "WHERE org_id = p.org_id AND project_id = p.project_id), "
                "(SELECT authority_mode FROM tenant_authority_modes WHERE org_id = p.org_id), "
                "'legacy_sqlite') = 'postgres_canonical' "
                # TOCTOU guard: the insert commits only if the org is STILL
                # active with the exact tier the entitlement evaluation used —
                # both re-read atomically with the insert itself.
                "AND EXISTS (SELECT 1 FROM orgs o WHERE o.org_id = p.org_id "
                "AND o.status = 'active' AND o.tier IS NOT DISTINCT FROM %(pinned_tier)s) "
                "ON CONFLICT (org_id, project_id, idempotency_key) "
                "WHERE idempotency_key IS NOT NULL DO NOTHING RETURNING " + _job_columns(),
                {"job_id": new_uuid(), "org_id": org_id, "project_id": project_id,
                 "tenant": str(request_tenant_id), "tool": tool_name, "params": Jsonb(params),
                 "input_version_id": input_version_id, "key": idempotency_key,
                 "fingerprint": fingerprint,
                 "execution": Jsonb(execution_context),
                 "max_attempts": max_attempts, "pinned_tier": pinned_tier},
            )
            row = cur.fetchone()
            if row is not None:
                cur.executemany(
                    "INSERT INTO job_snapshot_pins "
                    "(org_id, project_id, job_id, snapshot_kind, snapshot_id) "
                    "VALUES (%(org)s, %(project)s, %(job)s, %(kind)s, %(snapshot)s)",
                    [{"org": org_id, "project": project_id, "job": row["job_id"],
                      "kind": kind, "snapshot": uuid.UUID(pin["snapshot_id"])}
                     for kind, pin in snapshot_pins.items()],
                )
                return _record(row)
            existing = _existing_by_idempotency_key(cur, org_id, project_id, idempotency_key)
            if existing is None:
                # No row and no idempotent twin: either a project predicate
                # failed, or the org's status/tier changed between evaluation
                # and insert (the TOCTOU guard fired). Re-evaluate so a real
                # mid-flight downgrade denies with the documented envelope
                # instead of the generic project error.
                recheck, org_now = entitlements.stored_job_entitlement_verdict(org_id, "solve")
                if recheck is not None:
                    raise entitlements.EntitlementDenied(recheck)
                if org_now is not None and org_now.tier != pinned_tier:
                    # The tier changed mid-flight to ANOTHER entitled tier
                    # (e.g. hosted_pro -> hosted_starter): the guard refused
                    # conservatively, but a retry should succeed — say so,
                    # retryably, instead of blaming the project.
                    raise entitlements.EntitlementDenied(
                        entitlements.entitlement_state_conflict_response("solve"))
                raise ValueError("project is unavailable or not postgres_canonical")
            if existing["submission_fingerprint"] != fingerprint:
                raise ValueError("idempotency key already exists with different run input")
            return _record(existing)


def _existing_by_idempotency_key(cur: Any, org_id: uuid.UUID, project_id: uuid.UUID,
                                 idempotency_key: str) -> Optional[Dict[str, Any]]:
    cur.execute(
        "SELECT " + _job_columns() + ", submission_fingerprint FROM jobs "
        "WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
        "AND idempotency_key = %(key)s AND deleted_at IS NULL",
        {"org_id": org_id, "project_id": project_id, "key": idempotency_key},
    )
    return cur.fetchone()


def claim_next(worker_id: str, *, lease_seconds: float = 30,
               now: Optional[datetime] = None,
               request_tenant_id: Optional[str] = None,
               tool_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if not worker_id or lease_seconds <= 0:
        raise ValueError("worker_id and a positive lease are required")
    if tool_name is not None and (not isinstance(tool_name, str) or not tool_name.strip()):
        raise ValueError("tool_name must be a nonblank string when supplied")
    current = _now(now)
    expires = current + timedelta(seconds=lease_seconds)
    with connection() as conn:
        with conn.cursor() as cur:
            # Exhausted expired work becomes a durable failure instead of staying claimable forever.
            cur.execute(
                "UPDATE jobs SET status = 'failed', error = %(error)s, finished_at = %(now)s, "
                "updated_at = %(now)s, lease_owner = NULL, lease_expires_at = NULL "
                "WHERE status = 'running' AND lease_expires_at < %(now)s "
                f"AND execution_context->>'schema' IS DISTINCT FROM '{PROJECT_GRAPH_JOB_SCHEMA}' "
                "AND (%(tool)s::text IS NULL OR tool_name = %(tool)s::text) "
                "AND attempt >= max_attempts AND deleted_at IS NULL",
                {"now": current, "error": Jsonb({"error_code": "ATTEMPTS_EXHAUSTED",
                                                  "message": "maximum attempts exhausted",
                                                  "retryable": False}),
                 "tool": tool_name},
            )
            cur.execute(
                "WITH candidate AS (SELECT j.job_id FROM jobs j "
                "WHERE j.deleted_at IS NULL AND j.request_tenant_id IS NOT NULL "
                f"AND j.execution_context->>'schema' IS DISTINCT FROM '{PROJECT_GRAPH_JOB_SCHEMA}' "
                "AND (%(tenant)s::text IS NULL OR j.request_tenant_id = %(tenant)s::text) "
                "AND (%(tool)s::text IS NULL OR j.tool_name = %(tool)s::text) "
                "AND j.attempt < j.max_attempts "
                "AND (j.status = 'queued' OR (j.status = 'running' AND j.lease_expires_at < %(now)s)) "
                # A job whose project was soft-deleted after enqueue must not be
                # dispatched: running it writes fresh canonical rows into a
                # project no reader can see. Enqueue already refuses a dead
                # project (submit_job binds p.deleted_at IS NULL); this closes
                # the window where the delete lands BETWEEN enqueue and claim.
                "AND EXISTS (SELECT 1 FROM live_projects lp "
                "WHERE lp.org_id = j.org_id AND lp.project_id = j.project_id) "
                "AND COALESCE((SELECT authority_mode FROM live_project_authority_modes "
                "WHERE org_id = j.org_id AND project_id = j.project_id), "
                "(SELECT authority_mode FROM tenant_authority_modes WHERE org_id = j.org_id), "
                "'legacy_sqlite') = 'postgres_canonical' "
                "ORDER BY j.created_at, j.job_id FOR UPDATE OF j SKIP LOCKED LIMIT 1) "
                "UPDATE jobs j SET status = 'running', attempt = j.attempt + 1, "
                "lease_owner = %(worker)s, lease_expires_at = %(expires)s, "
                "heartbeat_at = %(now)s, started_at = COALESCE(j.started_at, %(now)s), "
                "updated_at = %(now)s FROM candidate c WHERE j.job_id = c.job_id "
                "RETURNING " + ", ".join("j." + c.strip() for c in _job_columns().split(",")),
                {"now": current, "expires": expires, "worker": worker_id,
                 "tenant": request_tenant_id, "tool": tool_name},
            )
            return _record(cur.fetchone())


def heartbeat(job_id: uuid.UUID, worker_id: str, *, lease_seconds: float = 30,
              now: Optional[datetime] = None) -> bool:
    current = _now(now)
    expires = current + timedelta(seconds=lease_seconds)
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE jobs SET heartbeat_at = %(now)s, lease_expires_at = %(expires)s, "
                "updated_at = %(now)s WHERE job_id = %(job_id)s AND status = 'running' "
                f"AND execution_context->>'schema' IS DISTINCT FROM '{PROJECT_GRAPH_JOB_SCHEMA}' "
                "AND lease_owner = %(worker)s AND lease_expires_at >= %(now)s",
                {"now": current, "expires": expires, "job_id": job_id, "worker": worker_id},
            )
            return cur.rowcount == 1


def _validate_success(row: Any, result: Dict[str, Any], provenance: Dict[str, Any]) -> None:
    if not isinstance(result, dict) or not isinstance(result.get("solver_result"), dict):
        raise ValueError("successful solve requires an object solver_result")
    if result.get("solver") != row["tool_name"]:
        raise ValueError("solver identity does not match durable job tool")
    if not isinstance(result.get("solver_input"), dict):
        raise ValueError("successful solve requires an object solver_input")
    for name in ("request_sha256", "input_sha256", "result_sha256"):
        if not isinstance(result.get(name), str) or not _HASH_RE.fullmatch(result[name]):
            raise ValueError(f"successful solve requires a lowercase SHA-256 {name}")
    expected_request_hash = hashlib.sha256(
        json.dumps(row["params"], sort_keys=True, separators=(",", ":"),
                   ensure_ascii=False).encode("utf-8")).hexdigest()
    if result["request_sha256"] != expected_request_hash:
        raise ValueError("request_sha256 does not match durable job params")
    expected_input_hash = hashlib.sha256(
        json.dumps(result["solver_input"], sort_keys=True, separators=(",", ":"),
                   ensure_ascii=False).encode("utf-8")).hexdigest()
    if result["input_sha256"] != expected_input_hash:
        raise ValueError("input_sha256 does not match solver_input")
    expected_result_hash = hashlib.sha256(
        json.dumps(result["solver_result"], sort_keys=True, separators=(",", ":"),
                   ensure_ascii=False).encode("utf-8")).hexdigest()
    if result["result_sha256"] != expected_result_hash:
        raise ValueError("result_sha256 does not match solver_result")
    if not isinstance(provenance, dict):
        raise ValueError("successful solve requires provenance")
    attempt = provenance.get("attempt")
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt != row["attempt"]:
        raise ValueError("provenance attempt does not match the durable attempt")
    if provenance.get("execution_path") != "local":
        raise ValueError("first canonical solver requires local execution_path")
    for name in ("solver_revision", "source_sha256", "runtime"):
        if not isinstance(provenance.get(name), str) or not provenance[name].strip():
            raise ValueError(f"successful solve requires nonblank {name}")
        if result.get(name) != provenance[name]:
            raise ValueError(f"result {name} does not match provenance")
    if not _HASH_RE.fullmatch(provenance["source_sha256"]):
        raise ValueError("successful solve requires a lowercase SHA-256 source_sha256")


def complete_solve(job_id: uuid.UUID, worker_id: str, result_payload: Dict[str, Any],
                   provenance: Dict[str, Any], *, now: Optional[datetime] = None) -> str:
    current = _now(now)
    fingerprint = _fingerprint("canonical-job-success",
                               {"result": result_payload, "provenance": provenance})
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM jobs WHERE job_id = %(job_id)s FOR UPDATE", {"job_id": job_id})
            row = cur.fetchone()
            if row is None:
                return "missing"
            if _is_project_graph_job(row):
                return "conflict"
            _validate_success(row, result_payload, provenance)
            if row["status"] in _TERMINAL:
                if row["terminal_fingerprint"] == fingerprint:
                    return "duplicate"
                cur.execute(
                    "UPDATE jobs SET terminal_conflict = %(conflict)s, updated_at = %(now)s "
                    "WHERE job_id = %(job_id)s",
                    {"conflict": Jsonb({"result": result_payload, "provenance": provenance,
                                        "receivedAt": current.isoformat()}),
                     "now": current, "job_id": job_id},
                )
                return "conflict"
            if row["status"] != "running" or row["lease_owner"] != worker_id \
                    or row["lease_expires_at"] is None or row["lease_expires_at"] < current:
                return "not_owner"
            solve_payload = {"jobId": str(job_id), "toolName": row["tool_name"],
                             "inputVersionId": (str(row["input_version_id"])
                                                if row["input_version_id"] else None),
                             **result_payload, "provenance": provenance}
            cur.execute(
                "SELECT p.snapshot_kind, p.snapshot_id, s.content_sha256, s.source_sha256, "
                "s.review_state FROM job_snapshot_pins p JOIN platform_snapshots s "
                "ON s.snapshot_id = p.snapshot_id AND s.snapshot_kind = p.snapshot_kind "
                "WHERE p.org_id = %(org)s AND p.project_id = %(project)s AND p.job_id = %(job)s "
                "ORDER BY p.snapshot_kind",
                {"org": row["org_id"], "project": row["project_id"], "job": job_id},
            )
            pin_rows = cur.fetchall()
            if {pin["snapshot_kind"] for pin in pin_rows} != set(_SNAPSHOT_KINDS):
                raise ValueError("successful solve requires catalog, standards, and AHJ pins")
            solve_payload["snapshotPins"] = {
                pin["snapshot_kind"]: {
                    "snapshot_id": str(pin["snapshot_id"]),
                    "content_sha256": pin["content_sha256"],
                    "source_sha256": pin["source_sha256"],
                    "review_state": pin["review_state"],
                }
                for pin in pin_rows
            }
            solve_digest = canonical_hash("solve-record", solve_payload)
            solve_id = new_uuid()
            solve_key = f"job:{job_id}:solve"
            cur.execute(
                "INSERT INTO solve_records (solve_id, org_id, project_id, payload, idempotency_key, "
                "hash_algorithm, hash_canonicalization, hash_domain, hash_value) "
                "VALUES (%(id)s, %(org)s, %(project)s, %(payload)s, %(key)s, %(algorithm)s, "
                "%(canonicalization)s, %(domain)s, %(value)s) RETURNING solve_id",
                {"id": solve_id, "org": row["org_id"], "project": row["project_id"],
                 "payload": Jsonb(solve_payload), "key": solve_key, **solve_digest.to_dict()},
            )
            _insert_outbox(cur, row["org_id"], row["project_id"], "solve_record", solve_id,
                           "solve.recorded", {"solveId": str(solve_id), "jobId": str(job_id)})
            cur.executemany(
                "INSERT INTO solve_snapshot_pins "
                "(org_id, project_id, solve_id, snapshot_kind, snapshot_id) "
                "VALUES (%(org)s, %(project)s, %(solve)s, %(kind)s, %(snapshot)s)",
                [{"org": row["org_id"], "project": row["project_id"], "solve": solve_id,
                  "kind": pin["snapshot_kind"], "snapshot": pin["snapshot_id"]}
                 for pin in pin_rows],
            )
            history_payload = {"jobId": str(job_id), "solveId": str(solve_id),
                               "solveHash": solve_digest.value,
                               "resultHash": result_payload["result_sha256"]}
            history_digest = canonical_hash(
                "history-operation", {"operationType": "solve.completed",
                                      "payload": history_payload})
            operation_id = new_uuid()
            history_key = f"job:{job_id}:history"
            cur.execute(
                "INSERT INTO history_operations (operation_id, org_id, project_id, operation_type, "
                "payload, idempotency_key, hash_algorithm, hash_canonicalization, hash_domain, hash_value) "
                "VALUES (%(id)s, %(org)s, %(project)s, 'solve.completed', %(payload)s, %(key)s, "
                "%(algorithm)s, %(canonicalization)s, %(domain)s, %(value)s)",
                {"id": operation_id, "org": row["org_id"], "project": row["project_id"],
                 "payload": Jsonb(history_payload), "key": history_key,
                 **history_digest.to_dict()},
            )
            _insert_outbox(cur, row["org_id"], row["project_id"], "history_operation",
                           operation_id, "history.operation.appended",
                           {"operationId": str(operation_id), "jobId": str(job_id)})
            stored_result = {**result_payload, "solve_id": str(solve_id),
                             "solve_hash": solve_digest.value,
                             "history_operation_id": str(operation_id),
                             "history_hash": history_digest.value,
                             "snapshotPins": solve_payload["snapshotPins"],
                             "execution_provenance": provenance}
            cur.execute(
                "UPDATE jobs SET status = 'succeeded', result = %(result)s, error = NULL, "
                "provenance = %(provenance)s, terminal_fingerprint = %(fingerprint)s, "
                "finished_at = %(now)s, updated_at = %(now)s, lease_owner = NULL, "
                "lease_expires_at = NULL WHERE job_id = %(job_id)s AND status = 'running' "
                "AND lease_owner = %(worker)s AND lease_expires_at >= %(now)s "
                "AND attempt = %(attempt)s",
                {"result": Jsonb(stored_result), "provenance": Jsonb(provenance),
                 "fingerprint": fingerprint, "now": current, "job_id": job_id,
                 "worker": worker_id, "attempt": row["attempt"]},
            )
            if cur.rowcount != 1:
                raise RuntimeError("terminal compare-and-set lost after row lock")
            return "applied"


def fail_or_retry(job_id: uuid.UUID, worker_id: str, error: Dict[str, Any],
                  provenance: Dict[str, Any], *, now: Optional[datetime] = None) -> str:
    current = _now(now)
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM jobs WHERE job_id = %(job_id)s FOR UPDATE", {"job_id": job_id})
            row = cur.fetchone()
            if row is not None and _is_project_graph_job(row):
                return "conflict"
            if not isinstance(error, dict) or not isinstance(error.get("message"), str) \
                    or not error["message"].strip():
                raise ValueError("worker failure requires a nonblank error message")
            if row is None:
                return "missing"
            attempt = provenance.get("attempt") if isinstance(provenance, dict) else None
            if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt != row["attempt"]:
                raise ValueError("failure provenance attempt does not match the durable attempt")
            if row["status"] in _TERMINAL:
                return "duplicate" if row["status"] == "failed" and row["error"] == error else "conflict"
            if row["status"] != "running" or row["lease_owner"] != worker_id \
                    or row["lease_expires_at"] is None or row["lease_expires_at"] < current:
                return "not_owner"
            retry = error.get("retryable") is True and row["attempt"] < row["max_attempts"]
            status = "queued" if retry else "failed"
            cur.execute(
                "UPDATE jobs SET status = %(status)s, error = %(error)s, provenance = %(provenance)s, "
                "updated_at = %(now)s, finished_at = %(finished)s, lease_owner = NULL, "
                "lease_expires_at = NULL, terminal_fingerprint = %(fingerprint)s "
                "WHERE job_id = %(job_id)s AND status = 'running' AND lease_owner = %(worker)s "
                "AND lease_expires_at >= %(now)s AND attempt = %(attempt)s",
                {"status": status, "error": Jsonb(error), "provenance": Jsonb(provenance),
                 "now": current, "finished": None if retry else current,
                 "fingerprint": (None if retry else _fingerprint(
                     "canonical-job-failure", {"error": error, "provenance": provenance})),
                 "job_id": job_id, "worker": worker_id, "attempt": row["attempt"]},
            )
            return "retry" if retry else "failed"


class _GraphLeaseLost(Exception):
    """Abort the caller's transaction after a late custody loss."""


def _graph_binding_error():
    from .project_graph_store import ProjectContextError
    raise ProjectContextError("SIP_R4_JOB_BINDING_MISMATCH")


def _graph_ids(row):
    """Validate durable identities before using them as stored authority."""
    context = row.get("execution_context")
    try:
        context_keys = {"schema", "authority_mode", "execution_path",
            "drawing_id", "actor_binding_id", "checkout_fence",
            "tool_manifest_sha256", "parent_intake_sha256", "initialized"}
        # Keep the original closed context for every ordinary graph tool.
        if row.get("tool_name") == "solar-solve-proposal":
            context_keys.add("solve_binding")
            if isinstance(context, dict) and "xbench_solver_fault" in context:
                if type(context["xbench_solver_fault"]) is not str or context["xbench_solver_fault"] not in {"upstream-400", "timeout"}:
                    _graph_binding_error()
                context_keys.add("xbench_solver_fault")
        if row.get("tool_name") == "solar-commit-solve":
            context_keys.add("trusted_proposal")
        if (row["kind"] != "run" or type(context) is not dict
                or set(context) != context_keys
                or context["schema"] != PROJECT_GRAPH_JOB_SCHEMA
                or context["authority_mode"] != "postgres_canonical"
                or context["execution_path"] != "local"
                or type(context["initialized"]) is not bool
                or not row["request_tenant_id"]
                or type(row["params"]) is not dict
                or type(row["attempt"]) is not int or row["attempt"] < 0
                or type(row["max_attempts"]) is not int or row["max_attempts"] != 3
                or not isinstance(row["tool_name"], str)
                or (context["initialized"] and row["tool_name"] != "solar-settings")
                or context["initialized"] != ("initialize" in row["params"])
                or not isinstance(context["tool_manifest_sha256"], str)
                or not isinstance(context["parent_intake_sha256"], str)
                or not _HASH_RE.fullmatch(context["parent_intake_sha256"])
                or not isinstance(context["checkout_fence"], str)
                or re.fullmatch(r"[1-9][0-9]{0,18}", context["checkout_fence"]) is None
                or int(context["checkout_fence"]) > 9223372036854775807):
            _graph_binding_error()
        names = ("org_id", "project_id", "input_version_id", "job_id")
        ids = tuple(uuid.UUID(str(row[name])) for name in names)
        for name, value in zip(names, ids):
            if not isinstance(row[name], (str, uuid.UUID)) or str(row[name]) != str(value):
                _graph_binding_error()
        extra = tuple(uuid.UUID(context[name]) for name in ("drawing_id", "actor_binding_id"))
        if any(context[name] != str(value) for name, value in
               zip(("drawing_id", "actor_binding_id"), extra)):
            _graph_binding_error()
        if row["tool_name"] == "solar-solve-proposal":
            bound = context["solve_binding"]
            if (type(bound) is not dict or set(bound) != {
                    "frame_id", "phase", "expected_rev", "graph_sha256", "request"}
                    or type(bound["frame_id"]) is not str or not 1 <= len(bound["frame_id"]) <= 200
                    or bound["phase"] not in ("initial", "background")
                    or type(bound["expected_rev"]) is not int or bound["expected_rev"] < 0
                    or type(bound["graph_sha256"]) is not str
                    or not _HASH_RE.fullmatch(bound["graph_sha256"])
                    or type(bound["request"]) is not dict):
                _graph_binding_error()
        if row["tool_name"] == "solar-commit-solve":
            bound = context["trusted_proposal"]
            if (type(bound) is not dict or set(bound) != {"proposal_job_id",
                    "proposal_tool_manifest_sha256", "candidate_sha256", "request_sha256", "response_sha256"}
                    or type(bound["proposal_job_id"]) is not str
                    or str(uuid.UUID(bound["proposal_job_id"])) != bound["proposal_job_id"]
                    or type(bound["proposal_tool_manifest_sha256"]) is not str
                    or re.fullmatch(r"sha256:[0-9a-f]{64}", bound["proposal_tool_manifest_sha256"]) is None
                    or any(type(bound[key]) is not str or not _HASH_RE.fullmatch(bound[key])
                           for key in ("candidate_sha256", "request_sha256", "response_sha256"))):
                _graph_binding_error()
        return (*ids, *extra)
    except (ValueError, TypeError, KeyError, AttributeError):
        _graph_binding_error()


def _validate_graph_request(row, request):
    org, project, parent, job, drawing, actor = _graph_ids(row)
    context = row["execution_context"]
    expected = {
        "schema": "leaf.solar-project-graph-commit.v1",
        "organization_id": str(org), "project_id": str(project),
        "drawing_id": str(drawing), "parent_version_id": str(parent),
        "actor_binding_id": str(actor), "checkout_fence": context["checkout_fence"],
        "job_id": str(job), "attempt": row["attempt"], "tool": row["tool_name"],
        "tool_manifest_sha256": context["tool_manifest_sha256"],
        "parameters": row["params"], "parent_intake_sha256": context["parent_intake_sha256"],
        "initialized": context["initialized"],
    }
    if row["tool_name"] == "solar-commit-solve":
        expected["trusted_proposal"] = context["trusted_proposal"]
    elif type(request) is dict and "trusted_proposal" in request:
        _graph_binding_error()
    if (type(request) is not dict or type(request.get("attempt")) is not int
            or type(request.get("initialized")) is not bool
            or any(_canonical_json(request.get(key)) != _canonical_json(value)
                   for key, value in expected.items())):
        _graph_binding_error()


def _graph_scope(row, conn):
    from . import project_graph_store as graph
    org, project, _parent, _job, drawing, actor = _graph_ids(row)
    with conn.cursor() as cur:
        graph._scope(cur, org, project, drawing, actor_binding_id=actor)


def get_project_graph_job_by_key(org_id, project_id, idempotency_key, *, conn):
    from .project_graph_store import _ids
    _ids(org_id, project_id)
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM jobs WHERE org_id=%s AND project_id=%s "
                    "AND idempotency_key=%s FOR UPDATE",
                    (org_id, project_id, idempotency_key))
        return _record(cur.fetchone())


def _graph_replay(row, fingerprint):
    from .project_graph_store import ProjectContextError, refuse
    if row.get("deleted_at") is not None:
        refuse("CONTEXT_NOT_FOUND")
    if (not _is_project_graph_job(row)
            or row.get("submission_fingerprint") != fingerprint):
        raise ProjectContextError("SIP_R4_IDEMPOTENCY_CONFLICT")
    return row


def submit_project_graph_job(org_id, project_id, request_tenant_id, tool_name, params,
                             idempotency_key, *, input_version_id, execution_context,
                             submission_fingerprint, pinned_tier, conn, max_attempts=3):
    from . import project_graph_store as graph
    graph._ids(org_id, project_id, input_version_id)
    if max_attempts != 3 or type(max_attempts) is not int:
        _graph_binding_error()
    existing = get_project_graph_job_by_key(org_id, project_id, idempotency_key, conn=conn)
    if existing is not None:
        return _graph_replay(existing, submission_fingerprint)
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (job_id, org_id, project_id, request_tenant_id, kind, tool_name, "
            "params, idempotency_key, input_version_id, submission_fingerprint, execution_context, "
            "status, attempt, max_attempts) SELECT %(job)s, p.org_id, p.project_id, %(tenant)s, "
            "'run', %(tool)s, %(params)s, %(key)s, %(input)s, %(fingerprint)s, %(context)s, "
            "'queued', 0, 3 FROM projects p JOIN orgs o ON o.org_id=p.org_id "
            "WHERE p.org_id=%(org)s AND p.project_id=%(project)s AND p.deleted_at IS NULL "
            "AND p.status='active' AND o.status='active' "
            "AND EXISTS (SELECT 1 FROM drawing_versions v WHERE v.org_id=p.org_id "
            "AND v.project_id=p.project_id AND v.version_id=%(input)s AND v.deleted_at IS NULL) "
            "AND o.tier IS NOT DISTINCT FROM %(pinned_tier)s "
            "AND (%(pinned_tier)s IS DISTINCT FROM 'demo_live' OR o.account_class = 'demo') "
            "ON CONFLICT (org_id, project_id, idempotency_key) WHERE idempotency_key IS NOT NULL "
            "DO NOTHING RETURNING *",
            {"job": new_uuid(), "org": org_id, "project": project_id,
             "tenant": str(request_tenant_id), "tool": tool_name, "params": Jsonb(params),
             "key": idempotency_key, "input": input_version_id,
             "fingerprint": submission_fingerprint, "context": Jsonb(execution_context),
             "pinned_tier": pinned_tier})
        row = cur.fetchone()
    if row is None:
        existing = get_project_graph_job_by_key(org_id, project_id, idempotency_key, conn=conn)
        if existing is not None:
            return _graph_replay(existing, submission_fingerprint)
        denial, org = entitlements.stored_job_entitlement_verdict(org_id, "run")
        if denial is not None:
            raise entitlements.EntitlementDenied(denial)
        if org is not None and org.tier != pinned_tier:
            raise entitlements.EntitlementDenied(entitlements.entitlement_state_conflict_response("run"))
        graph.refuse("CONTEXT_NOT_FOUND")
    # Reserve the key BEFORE acquiring the artifact lock, including ON CONFLICT waiters.
    _graph_scope(row, conn)
    _org, _project, _parent, _job, drawing, actor = _graph_ids(row)
    binding = graph.resolve_version_binding(org_id, project_id, input_version_id,
                                            drawing_id=drawing, conn=conn)
    if not binding.is_head:
        graph.refuse("STALE_VERSION")
    graph.verify_checkout(org_id, project_id, drawing, actor_binding_id=actor,
                          expected_fence=int(execution_context["checkout_fence"]), conn=conn)
    return _record(row)


def _graph_population():
    return (
        "j.deleted_at IS NULL AND j.kind='run' AND j.execution_context->>'schema'=%(schema)s "
        "AND j.tool_name=%(tool)s AND j.request_tenant_id IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM live_projects p WHERE p.org_id=j.org_id "
        "AND p.project_id=j.project_id) "
        "AND EXISTS (SELECT 1 FROM orgs o WHERE o.org_id=j.org_id AND o.status='active') "
        "AND COALESCE((SELECT authority_mode FROM live_project_authority_modes "
        "WHERE org_id=j.org_id AND project_id=j.project_id), "
        "(SELECT authority_mode FROM tenant_authority_modes WHERE org_id=j.org_id), "
        "'legacy_sqlite')='postgres_canonical'")


def claim_project_graph_job(worker_id, *, tool_name, lease_seconds=30.0):
    if not isinstance(worker_id, str) or not worker_id.strip() or not isinstance(tool_name, str) \
            or not tool_name.strip() or lease_seconds <= 0:
        raise ValueError("worker, exact tool and positive lease are required")
    args = {"schema": PROJECT_GRAPH_JOB_SCHEMA, "tool": tool_name,
            "worker": worker_id, "seconds": lease_seconds,
            "error": Jsonb({"error_code": "ATTEMPTS_EXHAUSTED",
                "message": "maximum attempts exhausted", "retryable": False})}
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE jobs j SET status='failed', error=%(error)s, "
                "finished_at=clock_timestamp(), updated_at=clock_timestamp(), "
                "lease_owner=NULL, lease_expires_at=NULL WHERE " + _graph_population() +
                " AND j.status='running' AND j.lease_expires_at<=clock_timestamp() "
                "AND j.attempt>=j.max_attempts", args)
            cur.execute(
                "WITH candidate AS (SELECT j.job_id FROM jobs j WHERE " + _graph_population() +
                " AND j.attempt<j.max_attempts AND (j.status='queued' OR "
                "(j.status='running' AND j.lease_expires_at<=clock_timestamp())) "
                "ORDER BY j.created_at, j.job_id FOR UPDATE OF j SKIP LOCKED LIMIT 1) "
                "UPDATE jobs j SET status='running', attempt=j.attempt+1, lease_owner=%(worker)s, "
                "lease_expires_at=clock_timestamp()+%(seconds)s * interval '1 second', "
                "heartbeat_at=clock_timestamp(), started_at=COALESCE(j.started_at, clock_timestamp()), "
                "updated_at=clock_timestamp() FROM candidate c WHERE j.job_id=c.job_id RETURNING j.*",
                args)
            return _record(cur.fetchone())


def heartbeat_project_graph_job(job_id, worker_id, attempt, *, lease_seconds=30.0):
    if not isinstance(job_id, uuid.UUID) or type(attempt) is not int or attempt < 1 \
            or lease_seconds <= 0:
        return False
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE jobs SET heartbeat_at=clock_timestamp(), updated_at=clock_timestamp(), "
                "lease_expires_at=clock_timestamp()+%(seconds)s * interval '1 second' "
                "WHERE job_id=%(job)s AND kind='run' AND execution_context->>'schema'=%(schema)s "
                "AND status='running' AND deleted_at IS NULL AND lease_owner=%(worker)s "
                "AND attempt=%(attempt)s AND lease_expires_at>clock_timestamp()",
                {"job": job_id, "worker": worker_id, "attempt": attempt,
                 "schema": PROJECT_GRAPH_JOB_SCHEMA, "seconds": lease_seconds})
            return cur.rowcount == 1


def fail_project_graph_job(job_id, worker_id, attempt, error):
    if not isinstance(job_id, uuid.UUID) or type(attempt) is not int or attempt < 1:
        return "not_owner"
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM jobs WHERE job_id=%s AND deleted_at IS NULL FOR UPDATE",
                        (job_id,))
            row = cur.fetchone()
            if row is None:
                return "missing"
            if row["kind"] != "run" or not _is_project_graph_job(row):
                return "conflict"
            if row["status"] in _TERMINAL:
                return ("duplicate" if row["status"] == "failed" and row["error"] == error
                        and row["attempt"] == attempt
                        and isinstance(row["provenance"], dict)
                        and row["provenance"].get("worker_id") == worker_id else "conflict")
            retry = error.get("retryable") is True and attempt < row["max_attempts"]
            provenance = {"schema": PROJECT_GRAPH_JOB_SCHEMA, "attempt": attempt,
                          "worker_id": worker_id, "execution_path": "local"}
            cur.execute(
                "UPDATE jobs SET status=%(status)s, error=%(error)s, provenance=%(provenance)s, "
                "terminal_fingerprint=%(fingerprint)s, "
                "updated_at=clock_timestamp(), finished_at=CASE WHEN %(retry)s THEN NULL "
                "ELSE clock_timestamp() END, lease_owner=NULL, lease_expires_at=NULL "
                "WHERE job_id=%(job)s AND kind='run' AND execution_context->>'schema'=%(schema)s "
                "AND status='running' AND deleted_at IS NULL AND lease_owner=%(worker)s "
                "AND attempt=%(attempt)s AND lease_expires_at>clock_timestamp()",
                {"status": "queued" if retry else "failed", "error": Jsonb(error), "retry": retry,
                 "job": job_id, "worker": worker_id, "attempt": attempt,
                 "provenance": Jsonb(provenance), "fingerprint": None if retry else _fingerprint(
                     "canonical-project-graph-failure", {"error": error, "provenance": provenance}),
                 "schema": PROJECT_GRAPH_JOB_SCHEMA})
            return ("retry" if retry else "failed") if cur.rowcount == 1 else "not_owner"


def complete_project_graph_job(job_id, worker_id, attempt, completion, *, publish_and_prove, conn):
    from . import project_graph_store as graph
    graph._ids(job_id)
    fingerprint = _fingerprint("canonical-project-graph-success", completion)
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM jobs WHERE job_id=%s AND deleted_at IS NULL FOR UPDATE", (job_id,))
        row = cur.fetchone()
        if row is None:
            return "missing", None
        if row["kind"] != "run" or not _is_project_graph_job(row):
            return "conflict", None
        _graph_scope(row, conn)
        if row["status"] in _TERMINAL:
            if (row["status"] == "succeeded" and type(attempt) is int
                    and row["attempt"] == attempt and row["terminal_fingerprint"] == fingerprint):
                return "duplicate", row["result"]
            return "conflict", None
        observed = graph._clock(cur)
        if (row["status"] != "running" or row["lease_owner"] != worker_id
                or type(attempt) is not int or row["attempt"] != attempt
                or row["lease_expires_at"] is None or row["lease_expires_at"] <= observed):
            return "not_owner", None
        if type(completion) is not dict or set(completion) != {"request", "output_intake_sha256", "receipt"}:
            _graph_binding_error()
        _validate_graph_request(row, completion["request"])
        receipt = completion["receipt"]
        if (type(receipt) is not dict or receipt.get("output_intake_sha256") != completion["output_intake_sha256"]
                or not isinstance(completion["output_intake_sha256"], str)
                or not _HASH_RE.fullmatch(completion["output_intake_sha256"])
                or any(_canonical_json(receipt.get(key)) != _canonical_json(value)
                       for key, value in completion["request"].items())):
            _graph_binding_error()
        published = publish_and_prove(row, conn)
        if type(published) is not dict or {k: v for k, v in published.items() if k != "output_version_id"} != receipt:
            _graph_binding_error()
        output_id = uuid.UUID(published["output_version_id"])
        history_payload = {"jobId": str(job_id), "inputVersionId": str(row["input_version_id"]),
            "outputVersionId": published["output_version_id"],
            "requestHash": published["request_sha256"], "graphHash": published["graph_sha256"]}
        digest = canonical_hash("history-operation",
            {"operationType": "solar.graph.completed", "payload": history_payload})
        operation_id = new_uuid()
        cur.execute(
            "INSERT INTO history_operations (operation_id, org_id, project_id, operation_type, "
            "payload, idempotency_key, hash_algorithm, hash_canonicalization, hash_domain, hash_value) "
            "VALUES (%(id)s, %(org)s, %(project)s, 'solar.graph.completed', %(payload)s, %(key)s, "
            "%(algorithm)s, %(canonicalization)s, %(domain)s, %(value)s)",
            {"id": operation_id, "org": row["org_id"], "project": row["project_id"],
             "payload": Jsonb(history_payload), "key": f"job:{job_id}:history", **digest.to_dict()})
        _insert_outbox(cur, row["org_id"], row["project_id"], "history_operation", operation_id,
                       "history.operation.appended", {"operationId": str(operation_id), "jobId": str(job_id)})
        provenance = {"schema": PROJECT_GRAPH_JOB_SCHEMA, "attempt": attempt,
                      "worker_id": worker_id, "execution_path": "local"}
        result = {"graph_commit": published, "output_version_id": str(output_id),
                  "history_operation_id": str(operation_id), "history_hash": digest.value,
                  "execution_provenance": provenance}
        # Custody is the SELECT FOR UPDATE row lock above, with ownership verified under it.
        cur.execute(
            "UPDATE jobs SET status='succeeded', result=%(result)s, output_version_id=%(output)s, "
            "provenance=%(provenance)s, terminal_fingerprint=%(fingerprint)s, error=NULL, "
            "finished_at=clock_timestamp(), updated_at=clock_timestamp(), lease_owner=NULL, lease_expires_at=NULL "
            "WHERE job_id=%(job)s AND status='running' AND kind='run' "
            "AND execution_context->>'schema'=%(schema)s AND deleted_at IS NULL "
            "AND lease_owner=%(worker)s AND attempt=%(attempt)s",
            {"result": Jsonb(result), "output": output_id, "provenance": Jsonb(provenance),
             "fingerprint": fingerprint, "job": job_id, "schema": PROJECT_GRAPH_JOB_SCHEMA,
             "worker": worker_id, "attempt": attempt})
        if cur.rowcount != 1:
            raise _GraphLeaseLost()
        return "applied", result


def complete_project_solve_job(job_id, worker_id, attempt, completion, *, conn):
    """Settle a frozen proposal under the live lease without publishing a version."""
    from . import project_graph_store as graph, project_solve_store as exchanges
    graph._ids(job_id)
    fingerprint = _fingerprint("canonical-project-solve-success", completion)
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM jobs WHERE job_id=%s AND deleted_at IS NULL FOR UPDATE", (job_id,))
        row = cur.fetchone()
        if row is None:
            return "missing", None
        if row["tool_name"] != "solar-solve-proposal" or not _is_project_graph_job(row):
            return "conflict", None
        _graph_scope(row, conn)
        if row["status"] in _TERMINAL:
            if (row["status"] == "succeeded" and type(attempt) is int
                    and row["attempt"] == attempt and row["terminal_fingerprint"] == fingerprint):
                return "duplicate", row["result"]
            return "conflict", None
        observed = graph._clock(cur)
        if (row["status"] != "running" or row["lease_owner"] != worker_id
                or type(attempt) is not int or row["attempt"] != attempt
                or row["lease_expires_at"] is None or row["lease_expires_at"] <= observed):
            return "not_owner", None
        org, proj, _parent, _job, drawing, _actor = _graph_ids(row)
        exchange = exchanges.read_completed_exchange(org, proj, drawing, job_id, conn=conn)
        required = {"schema", "candidate_sha256", "request_sha256", "response_sha256",
                    "frame_id", "phase", "candidate_summary", "execution_provenance"}
        if (type(completion) is not dict
                or set(completion) not in (required, required | {"terminal_frame_membership"})
                or completion["schema"] != "leaf.solar-solve-proposal.v1"
                or any(completion[name] != exchange[name] for name in (
                    "candidate_sha256", "request_sha256", "response_sha256", "frame_id", "phase"))
                or type(completion["candidate_summary"]) is not list
                or len(completion["candidate_summary"]) > 4096):
            _graph_binding_error()
        from solar_project_solve import project_solve_job_provenance
        project_solve_job_provenance(job_id, completion, conn=conn)
        history_payload = {"jobId": str(job_id), "inputVersionId": str(row["input_version_id"]),
            "candidateSha256": exchange["candidate_sha256"], "requestHash": exchange["request_sha256"],
            "responseHash": exchange["response_sha256"]}
        digest = canonical_hash("history-operation",
            {"operationType": "solar.solve.proposed", "payload": history_payload})
        operation_id = new_uuid()
        cur.execute(
            "INSERT INTO history_operations (operation_id, org_id, project_id, operation_type, "
            "payload, idempotency_key, hash_algorithm, hash_canonicalization, hash_domain, hash_value) "
            "VALUES (%(id)s, %(org)s, %(project)s, 'solar.solve.proposed', %(payload)s, %(key)s, "
            "%(algorithm)s, %(canonicalization)s, %(domain)s, %(value)s)",
            {"id": operation_id, "org": org, "project": proj, "payload": Jsonb(history_payload),
             "key": f"job:{job_id}:history", **digest.to_dict()})
        _insert_outbox(cur, org, proj, "history_operation", operation_id,
            "history.operation.appended", {"operationId": str(operation_id), "jobId": str(job_id)})
        # Custody is the SELECT FOR UPDATE row lock above, with ownership verified under it.
        cur.execute(
            "UPDATE jobs SET status='succeeded', result=%(result)s, output_version_id=NULL, "
            "provenance=%(provenance)s, terminal_fingerprint=%(fingerprint)s, error=NULL, "
            "finished_at=clock_timestamp(), updated_at=clock_timestamp(), lease_owner=NULL, lease_expires_at=NULL "
            "WHERE job_id=%(job)s AND status='running' AND kind='run' "
            "AND execution_context->>'schema'=%(schema)s AND deleted_at IS NULL "
            "AND lease_owner=%(worker)s AND attempt=%(attempt)s",
            {"result": Jsonb(completion), "provenance": Jsonb(completion["execution_provenance"]),
             "fingerprint": fingerprint, "job": job_id, "schema": PROJECT_GRAPH_JOB_SCHEMA,
             "worker": worker_id, "attempt": attempt})
        if cur.rowcount != 1:
            raise _GraphLeaseLost()
        return "applied", completion


def get_job_for_tenant(job_id: uuid.UUID, request_tenant_id: str) -> Optional[Dict[str, Any]]:
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT " + _job_columns() + " FROM jobs WHERE job_id = %(job_id)s "
                        "AND request_tenant_id = %(tenant)s AND deleted_at IS NULL",
                        {"job_id": job_id, "tenant": str(request_tenant_id)})
            return _record(cur.fetchone())


def list_jobs_for_tenant(request_tenant_id: str, limit: int = 20) -> List[Dict[str, Any]]:
    bounded = min(max(int(limit), 1), 100)
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT " + _job_columns() + " FROM jobs "
                        "WHERE request_tenant_id = %(tenant)s AND deleted_at IS NULL "
                        "ORDER BY created_at DESC LIMIT %(limit)s",
                        {"tenant": str(request_tenant_id), "limit": bounded})
            return [_record(row) for row in cur.fetchall()]


def record_worker_heartbeat(worker_id: str, tool_name: str, runtime: str,
                            source_revision: str, source_sha256: str, *,
                            now: Optional[datetime] = None) -> None:
    current = _now(now)
    if not all(isinstance(value, str) and value.strip()
               for value in (worker_id, tool_name, runtime, source_revision, source_sha256)):
        raise ValueError("worker heartbeat fields must be nonblank strings")
    if not _HASH_RE.fullmatch(source_sha256):
        raise ValueError("worker source_sha256 must be a lowercase SHA-256")
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO canonical_worker_heartbeats "
                "(worker_id, tool_name, runtime, source_revision, source_sha256, observed_at) "
                "VALUES (%(worker)s, %(tool)s, %(runtime)s, %(revision)s, %(source)s, %(now)s) "
                "ON CONFLICT (worker_id) DO UPDATE SET tool_name = EXCLUDED.tool_name, "
                "runtime = EXCLUDED.runtime, source_revision = EXCLUDED.source_revision, "
                "source_sha256 = EXCLUDED.source_sha256, "
                "observed_at = EXCLUDED.observed_at",
                {"worker": worker_id, "tool": tool_name, "runtime": runtime,
                 "revision": source_revision, "source": source_sha256, "now": current},
            )


def worker_health(tool_name: str, *, max_age_seconds: float = 15,
                  now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    current = _now(now)
    cutoff = current - timedelta(seconds=max_age_seconds)
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT worker_id, tool_name, runtime, source_revision, source_sha256, observed_at "
                "FROM canonical_worker_heartbeats WHERE tool_name = %(tool)s "
                "AND observed_at >= %(cutoff)s ORDER BY observed_at DESC LIMIT 1",
                {"tool": tool_name, "cutoff": cutoff},
            )
            return _record(cur.fetchone())


def worker_heartbeat(worker_id: str, *, max_age_seconds: float,
                     now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """Read a fresh heartbeat for exactly one worker, without claiming work."""
    current = _now(now)
    cutoff = current - timedelta(seconds=max_age_seconds)
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT worker_id, tool_name, runtime, source_revision, source_sha256, observed_at "
                "FROM canonical_worker_heartbeats WHERE worker_id = %(worker)s "
                "AND observed_at >= %(cutoff)s",
                {"worker": worker_id, "cutoff": cutoff},
            )
            return _record(cur.fetchone())
