"""Organisation-wide data export (P-153): the per-project export, composed.

One request exports every project the caller's organisation holds. It adds no
SQL of its own: projects are listed through ``store.list_projects`` and each is
exported through ``project_lifecycle.export_project``, so every project keeps its
own role check, receipt and idempotency replay exactly as the per-project route.

Contract:
  * fails closed on a cross-org actor (``OrgExportForbidden`` -> HTTP 403) before
    any read happens;
  * bounded: at most ``max_projects`` exports run, ``truncated`` says the rest
    exist, and the export loop never runs past the bound;
  * one project's failure is recorded as a typed code in its own row and never
    aborts the rest; exception text is not echoed into the manifest.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import uuid
import zipfile
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Protocol

from . import db, project_lifecycle, store

LOGGER = logging.getLogger(__name__)

MAX_PROJECTS_DEFAULT = 500


class OrgExportForbidden(PermissionError):
    """The verified actor belongs to a different organisation."""


def _error_code(exc: BaseException) -> str:
    if isinstance(exc, project_lifecycle.LifecycleUnavailable):
        return "not_found"
    if isinstance(exc, project_lifecycle.LifecycleForbidden):
        return "forbidden"
    if isinstance(exc, project_lifecycle.LifecycleConflict):
        return "conflict"
    if isinstance(exc, ValueError):
        return "invalid"
    return "export_failed"


def _export_ref(response: Dict[str, Any]) -> Dict[str, Any]:
    """The reference fields of one per-project export response (no file content)."""
    receipt = response.get("receipt") or {}
    return {
        "export_sha256": response.get("export_sha256"),
        "file_count": response.get("file_count"),
        "member_count": response.get("member_count"),
        "receipt_id": receipt.get("receipt_id"),
        "replayed": bool(response.get("replayed", False)),
    }


def export_org(
    org_id: uuid.UUID,
    actor: Any,
    *,
    idempotency_key: str,
    lifecycle: Any = project_lifecycle,
    list_projects: Callable[[uuid.UUID], List[Any]] = store.list_projects,
    max_projects: int = MAX_PROJECTS_DEFAULT,
) -> Dict[str, Any]:
    """Export every project of ``org_id`` for ``actor``; returns the manifest.

    ``actor`` carries ``org_id`` and ``binding_id`` (the lifecycle actor). The same
    idempotency key is passed to each per-project export; receipts are unique per
    (org, project, action, key), so a retry replays every project's receipt.
    """
    if getattr(actor, "org_id", None) != org_id:
        raise OrgExportForbidden("actor does not belong to this organisation")
    if isinstance(max_projects, bool) or not isinstance(max_projects, int) or max_projects < 1:
        raise ValueError("max_projects must be a positive integer")
    # Validate once up front so a bad key is one 422, not one error row per project.
    idempotency_key = project_lifecycle._validate_idempotency_key(idempotency_key)

    listed = list_projects(org_id)
    for project in listed:
        owner = getattr(project, "org_id", None)
        if not isinstance(owner, uuid.UUID) or owner != org_id:
            raise OrgExportForbidden("project does not belong to this organisation")
    truncated = len(listed) > max_projects
    rows: List[Dict[str, Any]] = []
    for project in listed[:max_projects]:
        project_id = project.project_id
        row: Dict[str, Any] = {
            "project_id": str(project_id),
            "name": getattr(project, "name", None),
        }
        try:
            response = lifecycle.export_project(
                org_id, project_id, actor.binding_id, idempotency_key=idempotency_key,
            )
        except Exception as exc:  # one project's failure never aborts the rest
            code = _error_code(exc)
            LOGGER.warning("org_export_project_failed org=%s project=%s code=%s exc=%s",
                           org_id, project_id, code, type(exc).__name__)
            row["error"] = code
        else:
            row["export_ref"] = _export_ref(response if isinstance(response, dict) else {})
        rows.append(row)

    return {
        "org_id": str(org_id),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "projects": rows,
        "truncated": truncated,
    }


def account_export_enabled() -> bool:
    return os.getenv("STUDIO_DATA_EXPORT", "0").strip().lower() in ("1", "true")


class ExportDelivery(Protocol):
    """Adapters must deduplicate by export ID and keep short-lived URLs private."""

    def store_private_zip(self, export_id: uuid.UUID, archive: bytes) -> str: ...

    def email_link(self, export_id: uuid.UUID, user_id: uuid.UUID, link: str) -> None: ...


class RecordingDelivery:
    """Retain only the last call IDs, never archive contents or links."""

    stored = emailed = None

    def store_private_zip(self, export_id, archive):
        self.stored = export_id
        return ""

    def email_link(self, export_id, user_id, link):
        self.emailed = export_id


delivery: ExportDelivery = RecordingDelivery()


def _identity(conn, org_id, binding_id):
    row = conn.execute(
        "SELECT b.platform_user_id, b.external_subject FROM identity_bindings b "
        "JOIN orgs o ON o.org_id = b.platform_tenant_id "
        "WHERE b.platform_tenant_id = %s AND b.binding_id = %s "
        "AND b.status = 'active' AND o.status = 'active'", (org_id, binding_id),
    ).fetchone()
    if not row:
        raise project_lifecycle.LifecycleUnavailable()
    return row


def request_account_export(actor, key: str) -> uuid.UUID:
    key = project_lifecycle._validate_idempotency_key(key)
    with db.connection() as conn:
        user_id = _identity(conn, actor.org_id, actor.binding_id)["platform_user_id"]
        # The two unique indexes arbitrate concurrent retries and competing keys.
        row = conn.execute(
            "INSERT INTO studio_data_exports (export_id, org_id, user_id, binding_id, idempotency_key) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING export_id",
            (uuid.uuid4(), actor.org_id, user_id, actor.binding_id, key),
        ).fetchone()
        if not row:
            row = conn.execute(
                "SELECT export_id FROM studio_data_exports "
                "WHERE org_id = %s AND user_id = %s AND idempotency_key = %s",
                (actor.org_id, user_id, key),
            ).fetchone()
        if not row:
            raise project_lifecycle.LifecycleConflict("An export is already active")
        return row["export_id"]


def account_export_state(actor, export_id: uuid.UUID) -> dict:
    with db.connection() as conn:
        user_id = _identity(conn, actor.org_id, actor.binding_id)["platform_user_id"]
        row = conn.execute(
            "SELECT export_id, state FROM studio_data_exports "
            "WHERE org_id = %s AND user_id = %s AND export_id = %s",
            (actor.org_id, user_id, export_id),
        ).fetchone()
        if not row:
            raise project_lifecycle.LifecycleUnavailable()
        return row


# Match lifecycle read authority even for tenant owners. Project children
# must match both keys. Keep object-store locators and tool events private.
_VISIBLE_PROJECTS = """
    WITH visible AS (
        SELECT p.org_id, p.project_id, p.name, p.status, p.created_at
        FROM live_projects p JOIN project_member_bindings m USING (org_id, project_id)
        WHERE p.org_id = %(org)s AND m.binding_id = %(binding)s AND m.status = 'active'
    )
"""
_PROJECT_DATA = {
    "projects": "SELECT * FROM visible",
    "drawings": "SELECT project_id, drawing_id, d.name, d.status, d.created_at "
                "FROM visible JOIN drawing_artifacts d USING (org_id, project_id)",
    "drawing_versions": "SELECT project_id, drawing_id, version_id, seq, d.created_at "
                        "FROM visible JOIN drawing_versions d USING (org_id, project_id) "
                        "WHERE d.deleted_at IS NULL",
    "tools": "SELECT project_id, tool_id, t.name, version, manifest, t.created_at "
             "FROM visible JOIN built_tools t USING (org_id, project_id) WHERE t.deleted_at IS NULL",
    "files": "SELECT project_id, file_id, path, media_type, revision, content, plugin_history "
             "FROM visible JOIN project_files USING (org_id, project_id)",
    "messages": "SELECT project_id, conversation_id, title, message_id, content, m.created_at "
                "FROM visible JOIN conversations USING (org_id, project_id) "
                "LEFT JOIN conversation_messages m USING (org_id, project_id, conversation_id) "
                "ORDER BY conversation_id, m.created_at",
    "chats": "SELECT project_id, session_id, seq, type, data_json->>'text' AS text, e.created_at "
             "FROM visible JOIN app_sessions USING (org_id, project_id) "
             "JOIN app_session_events e USING (session_id) "
             "WHERE type IN ('turn_started', 'text_delta') ORDER BY session_id, seq",
}


def _account_zip(conn, job) -> bytes:
    org = job["org_id"]
    identity = _identity(conn, org, job["binding_id"])
    if identity["platform_user_id"] != job["user_id"]:
        raise OrgExportForbidden()
    # Same owner digest as server/routers/studio_tickets.py.
    owner = hashlib.sha256(json.dumps([str(org), identity["external_subject"]]).encode()).hexdigest()
    params = {"org": org, "binding": job["binding_id"], "owner": owner, "principal": str(org)}
    queries = {name: _VISIBLE_PROJECTS + sql for name, sql in _PROJECT_DATA.items()}
    queries["tickets"] = (
        "SELECT id, report, status, version, instructions, comment, updated_at "
        "FROM studio_tickets WHERE owner = %(owner)s"
    )
    queries["usage"] = (
        "SELECT event_id, usd, source, payer, created_at FROM studio_usage_events "
        "WHERE principal_kind = 'org' AND principal_id IN (%(principal)s, 'trial:' || %(principal)s)"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, sql in queries.items():
            with archive.open(name + ".json", "w") as entry:
                entry.write(b"[")
                for index, row in enumerate(conn.execute(sql, params)):
                    if index:
                        entry.write(b",")
                    entry.write(json.dumps(row, default=str).encode())
                entry.write(b"]")
    return buffer.getvalue()


def run_account_export(export_id: uuid.UUID) -> None:
    """A replay can reclaim an expired lease. Only its current holder may publish."""
    if not account_export_enabled():
        return
    token = uuid.uuid4()
    with db.connection() as conn:
        job = conn.execute(
            "UPDATE studio_data_exports SET state = 'running', lease_token = %s, "
            "lease_until = now() + interval '10 minutes' WHERE export_id = %s "
            "AND (state = 'queued' OR (state = 'running' AND lease_until <= now())) "
            "RETURNING org_id, user_id, binding_id", (token, export_id),
        ).fetchone()
    if not job:
        return

    def renew():
        with db.connection() as conn:
            identity = _identity(conn, job["org_id"], job["binding_id"])
            if identity["platform_user_id"] != job["user_id"]:
                raise OrgExportForbidden()
            return conn.execute(
                "UPDATE studio_data_exports SET lease_until = now() + interval '10 minutes' "
                "WHERE export_id = %s AND lease_token = %s AND lease_until > now() "
                "RETURNING export_id", (export_id, token),
            ).fetchone()

    try:
        data = db.run_transaction(lambda conn: _account_zip(conn, job),
                                  isolation="repeatable read", read_only=True)
        if not renew():
            return
        link = delivery.store_private_zip(export_id, data)
        if not renew():
            return
        delivery.email_link(export_id, job["user_id"], link)
        state = "completed"
    except Exception:
        # Provider errors can contain signed URLs.
        state = "failed"
    with db.connection() as conn:
        conn.execute(
            "UPDATE studio_data_exports SET state = %s, lease_token = NULL, lease_until = NULL "
            "WHERE export_id = %s AND lease_token = %s AND lease_until > now()",
            (state, export_id, token),
        )
