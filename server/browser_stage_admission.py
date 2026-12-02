"""Project and actor scoped acknowledgement for long-running Browser Stage calls."""
import hashlib
import json

import browser_project_flow as flow


def _cursor():
    flow.platform_link._ensure_platform_package()
    from leaf_platform import db
    return db.cursor()


def admit(tenant, project_id, session, turn, body):
    request_id = body['source_request_id']
    current, _ = flow.authority(tenant, project_id, session, turn,
                                body['source_operation'], request_id, body)
    digest = hashlib.sha256(flow.canonical([session, turn, body])).hexdigest()
    with _cursor() as cur:
        cur.execute("""
            INSERT INTO browser_source_stage_admissions
                (tenant_id, project_id, actor_binding_id, source_request_id, payload_digest, state)
            VALUES (%s, %s, %s, %s, %s, 'staging')
            ON CONFLICT (tenant_id, project_id, source_request_id) DO NOTHING
            """, (*current, request_id, digest))
        inserted = cur.rowcount == 1
        if not inserted:
            cur.execute("""
                SELECT payload_digest FROM browser_source_stage_admissions
                WHERE tenant_id=%s AND project_id=%s AND actor_binding_id=%s AND source_request_id=%s
                """, (*current, request_id))
            row = cur.fetchone()
            if not row or row['payload_digest'] != digest:
                raise flow.FlowError(409)
    return current, inserted


def execute(tenant, current, session, turn, body):
    # Only the transaction that inserted the admission schedules this call.
    # A process loss leaves a durable ambiguous outcome and never resubmits a model call.
    outcome = 'unknown'
    status, diagnostic = None, None
    try:
        flow.mutate(tenant, current[1], session, turn, 'request', None, body)
        outcome = 'completed'
    except flow.FlowError as exc:
        status = exc.status
        diagnostic = getattr(exc, 'public_diagnostic', None)
    except Exception:
        # mutate records the private disposition in the original turn.
        pass
    finally:
        with _cursor() as cur:
            cur.execute("""
                UPDATE browser_source_stage_admissions SET state=%s, error_status=%s, error_diagnostic=%s::jsonb
                WHERE tenant_id=%s AND project_id=%s AND actor_binding_id=%s
                  AND source_request_id=%s AND state='staging'
                """, (outcome, status, json.dumps(diagnostic), *current, body['source_request_id']))


def acknowledgement(project_id, request_id):
    return {'schema': 'leaf.browser-source-stage.v1', 'state': 'staging',
            'project_id': project_id, 'source_request_id': request_id}


def poll(tenant, project_id, request_id):
    current = flow.scope(tenant, project_id)
    try:
        flow._uuid(request_id)
    except (TypeError, ValueError):
        raise flow.FlowError(404) from None
    with _cursor() as cur:
        cur.execute("""
            SELECT state, error_status, error_diagnostic, created_at < now() - interval '20 minutes' AS expired
            FROM browser_source_stage_admissions
            WHERE tenant_id=%s AND project_id=%s AND actor_binding_id=%s AND source_request_id=%s
            """, (*current, request_id))
        row = cur.fetchone()
    if not row:
        raise flow.FlowError(404)
    if flow.scope(tenant, project_id) != current:
        raise flow.FlowError(403)
    if row['state'] == 'staging' and not row['expired']:
        return acknowledgement(project_id, request_id), 202
    if row['state'] != 'completed':
        status = row.get('error_status') or 409
        diag = row.get('error_diagnostic') or {}
        if isinstance(diag, dict) and diag.get('source_request_id') == request_id:
            metadata = {k: diag[k] for k in ('author_subphase', 'author_http_status') if k in diag}
            raise flow._author_failure(status, 'author_unavailable', diag.get('phase'),
                                       diag.get('correlation_id'), request_id, metadata)
        raise flow.FlowError(status)
    return flow.read(tenant, project_id, request_id), 200
