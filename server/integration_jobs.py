"""Private, job-owned integration continuation. Never put this state in params."""
import json
import time

import integration_call_client as gateway
from integration_call_client import require
from integration_helpers import canonical, integration_slugs
from integration_runtime import validate_pause


def execution(job_id):
    import jobs
    if jobs.job_store_mode() == "postgres":
        return jobs._pg_store.execution(job_id)
    rows = jobs._query("SELECT execution_json FROM jobs WHERE job_id = ?", (job_id,))
    return json.loads(rows[0]["execution_json"])


def initialize(exe, tenant_id, job_id, owner):
    import uuid
    require(str(uuid.UUID(tenant_id)) == tenant_id)
    context = dict(subject_id=owner["subject_id"], tier=owner["tier"], job_id=job_id,
                   approved_receipt_ids=[])
    gateway.validate_context(context)
    exe["integration"] = dict(tenant_id=tenant_id, context=context, state=None)


def dispatch(job_id, tenant_id, tool):
    if not integration_slugs(tool.get("capabilities", [])):
        return {}, ""
    exe = execution(job_id)
    private = exe["integration"]
    context = private["context"]
    gateway.validate_context(context)
    require(context["job_id"] == job_id and private["tenant_id"] == tenant_id
            and exe["tool"] == tool and "pending" not in private)
    generation = len(context["approved_receipt_ids"])
    return {"integration_context": context, "integration_state": private["state"]}, f":{generation}"


def transition(job_id, tenant_id, exe, *, worker=None, approval=None):
    """Lease-fenced pause or compare-and-swap of one specific approval."""
    import jobs
    now = time.time()
    if jobs.job_store_mode() == "postgres":
        return jobs._pg_store.transition_integration(
            job_id, tenant_id, exe, worker, approval, now, jobs.tenant_max_inflight())
    with jobs._lock:
        conn = jobs._db()
        with conn:
            if worker:
                cursor = conn.execute(
                    "UPDATE jobs SET status='approval_required',progress='approval_required',"
                    "execution_json=?,lease_owner=NULL,lease_expires_at=NULL,heartbeat_at=NULL,"
                    "updated_at=? WHERE job_id=? AND tenant_id=? AND status='running' "
                    "AND lease_owner=? AND lease_expires_at>? AND progress<>'closed'",
                    (canonical(exe), now, job_id, tenant_id, worker, now))
            else:
                require(approval)
                cursor = conn.execute(
                    "UPDATE jobs SET status='submitted',progress='queued',attempt=0,"
                    "execution_json=?,updated_at=? WHERE job_id=? AND tenant_id=? "
                    "AND status='approval_required' "
                    "AND json_extract(execution_json,'$.integration.pending.approval_id')=? "
                    "AND (SELECT count(*) FROM jobs WHERE tenant_id=? "
                    "AND status IN ('submitted','running')) < ?",
                    (canonical(exe), now, job_id, tenant_id, approval, tenant_id,
                     jobs.tenant_max_inflight()))
            return cursor.rowcount == 1


def pause(job_id, tenant_id, worker, env):
    exe = execution(job_id)
    private = exe["integration"]
    context = private["context"]
    require(private["tenant_id"] == tenant_id and context["job_id"] == job_id)
    state = env["integration_state"]
    pending = env["pending_approval"]
    validate_pause(pending, state, context, integration_slugs(exe["tool"]["capabilities"]))
    previous = private["state"]
    if previous:
        require(state["binding"] == previous["binding"])
        for key, receipt in previous["receipts"].items():
            require(state["receipts"][key] == receipt
                    and canonical(state["cache"][key]) == canonical(previous["cache"][key]))
    private.update(state=state, pending=pending, expires=gateway.expiry(pending["expires_at"]))
    return transition(job_id, tenant_id, exe, worker=worker)


def owned(record, tenant_id, subject_id):
    require(record["status"] == "approval_required" and subject_id
            and record["tenant_id"] == tenant_id)
    exe = execution(record["job_id"])
    private = exe["integration"]
    context = private["context"]
    gateway.validate_context(context)
    require(private["tenant_id"] == tenant_id and context["subject_id"] == subject_id
            and context["job_id"] == record["job_id"])
    return exe


def resume(record, tenant_id, subject_id):
    import jobs
    try:
        exe = owned(record, tenant_id, subject_id)
        private = exe["integration"]
        pending, state, context = private["pending"], private["state"], private["context"]
        key = validate_pause(pending, state, context, integration_slugs(exe["tool"]["capabilities"]))
        job_id = record["job_id"]
        approval = pending["approval_id"]
        result = gateway.lookup_approved_result(approval, org_id=tenant_id,
                                                subject_id=subject_id, job_id=job_id)
        expected = dict(org_id=tenant_id, subject_id=subject_id, job_id=job_id,
                        approval_id=approval, argument_digest=pending["argument_digest"],
                        slug=pending["integration"]["slug"], tool_id=pending["tool_id"],
                        effect=pending["effect"])
        require(all(result[k] == v for k, v in expected.items()))
        completed = {k: result[k] for k in ("data", "receipt_id", "status")}
        gateway.validate_outcome(completed, {})
        receipt = completed["receipt_id"]
        require(receipt not in state["receipts"].values())
        state["cache"][key] = completed["data"]
        state["receipts"][key] = receipt
        context["approved_receipt_ids"].append(receipt)
        del private["pending"], private["expires"]
        jobs.ensure_started()
        require(gateway.expiry(pending["expires_at"]) > time.time())
        require(transition(job_id, tenant_id, exe, approval=approval))
    except Exception:
        return False
    jobs._redispatch_record(job_id)
    return True


def close_paused(*, expired=False, job_id=None, tenant_id=None):
    """Use the existing closed-job reaper without ever making the row claimable."""
    import jobs
    now = time.time()
    pg = jobs.job_store_mode() == "postgres"
    if expired:
        clause = ("(execution_json #>> '{integration,expires}')::double precision <= ?"
                  if pg else "json_extract(execution_json, '$.integration.expires') <= ?")
        value = now
    elif job_id is not None:
        clause, value = "job_id=?", job_id
    else:
        require(tenant_id)
        clause, value = "tenant_id=?", tenant_id
    table = "async_jobs" if pg else "jobs"
    sql = (f"UPDATE {table} SET status='submitted',progress=?,updated_at=? "
           f"WHERE status='approval_required' AND {clause}")
    args = (jobs.CLOSED_PROGRESS, now, value)
    if pg:
        import job_pg_store
        with job_pg_store._db().transaction() as conn:
            return conn.execute(sql.replace("?", "%s"), args).rowcount
    with jobs._lock:
        conn = jobs._db()
        with conn:
            return conn.execute(sql, args).rowcount
