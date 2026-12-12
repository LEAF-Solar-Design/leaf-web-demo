"""Short-lived Studio approval bindings and single-consumer results."""
import json


def _prune(conn):
    conn.execute("DELETE FROM workspace_integration_results WHERE expires_at <= now()")


def bind_job(conn, org_id, subject_id, job_id, approval_id, expires_at):
    # An empty receipt marks a pending approval. Never store its arguments.
    _prune(conn)
    conn.execute(
        "INSERT INTO workspace_integration_results "
        "(org_id, subject_id, job_id, approval_id, result_json, receipt_id, expires_at) "
        "VALUES (%s, %s, %s, %s, 'null', '', to_timestamp(%s))",
        (org_id, subject_id, job_id, approval_id, expires_at))


def approval_job(conn, org_id, subject_id, approval_id):
    row = conn.execute(
        "SELECT job_id FROM workspace_integration_results WHERE org_id=%s "
        "AND subject_id=%s AND approval_id=%s AND expires_at > now()",
        (org_id, subject_id, approval_id)).fetchone()
    return row["job_id"] if row else None


def put_result(conn, org_id, subject_id, job_id, approval_id, result, receipt_id):
    raw = json.dumps(result, ensure_ascii=False, allow_nan=False)
    if not receipt_id or len(raw.encode()) > 262144:
        raise ValueError("invalid integration result")
    _prune(conn)
    saved = conn.execute(
        "INSERT INTO workspace_integration_results AS r "
        "(org_id, subject_id, job_id, approval_id, result_json, receipt_id) "
        "VALUES (%s, %s, %s, %s, %s::jsonb, %s) "
        "ON CONFLICT (approval_id) DO UPDATE SET result_json=excluded.result_json, "
        "receipt_id=excluded.receipt_id, expires_at=excluded.expires_at "
        "WHERE r.org_id=excluded.org_id AND r.subject_id=excluded.subject_id "
        "AND r.job_id=excluded.job_id AND r.receipt_id=''",
        (org_id, subject_id, job_id, approval_id, raw, receipt_id))
    if saved.rowcount != 1:
        raise ValueError("integration approval conflict")


def take_result(conn, org_id, subject_id, job_id, approval_id):
    _prune(conn)
    row = conn.execute(
        "DELETE FROM workspace_integration_results WHERE org_id=%s AND subject_id=%s "
        "AND job_id=%s AND approval_id=%s AND expires_at > now() AND receipt_id<>'' "
        "RETURNING result_json, receipt_id",
        (org_id, subject_id, job_id, approval_id)).fetchone()
    if row is None:
        return None
    return dict(status="completed", data=row["result_json"], receipt_id=row["receipt_id"])
