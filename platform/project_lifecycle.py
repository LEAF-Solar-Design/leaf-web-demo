"""Durable, tenant-scoped browser-project lifecycle operations.

The generic project API remains backward compatible.  This module adds the
Malleable workspace lifecycle: blank project creation, project membership,
browser-owned files, clone/export/reset/delete, and sanitized action receipts.
Every operation derives tenant and actor identity at the API boundary, repeats
the binding checks inside one SERIALIZABLE transaction, and scopes every query
by both organization and project.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
import uuid
from datetime import timedelta
from pathlib import PurePosixPath
from typing import Any, Dict, Optional

from psycopg.errors import SerializationFailure, UniqueViolation
from psycopg.types.json import Jsonb

from .db import run_transaction, use_store_connection
from .models import new_uuid


PROJECT_ROLES = frozenset({"owner", "editor", "reviewer", "read_only"})
WRITE_ROLES = frozenset({"owner", "editor"})
MAX_FILE_BYTES = 1_048_576
PROJECT_DELETE_CHILD_TABLES = (
    "project_files", "project_materials", "project_reference_materials",
    "project_web_page_revisions", "project_drawing_checkouts", "built_tools",
    "drawing_comment_pins",  # 0148; replies cascade from their pin
)
# Retained in full, including receipt payloads and their artifact references.
PROJECT_DELETE_RETAINED_AUDIT_COLUMNS = (
    ("project_lifecycle_receipts", "*"),
    ("project_lifecycle_receipts", "result_json"),
    ("drawing_versions", "oss_object"),
    ("drawing_versions", "intake_ref"),
    ("drawing_versions", "provenance"),
    ("project_sizing_exchanges", "*"),
)
_RECEIPT_SECRET_KEYS = frozenset({
    "authorization", "password", "secret", "token", "api_key", "apikey",
    "access_token", "refresh_token", "oauth_token", "client_secret", "private_key",
    "cookie", "set_cookie",
})
_JWT_SHAPE = re.compile(
    r"^eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}$",
)


class LifecycleUnavailable(LookupError):
    """The tenant-scoped resource is absent or not visible to this actor."""


class LifecycleForbidden(PermissionError):
    """The verified actor lacks the required project role."""


class LifecycleConflict(RuntimeError):
    """An idempotency key or concurrent lifecycle state conflicts."""


def _canonical_digest(value: Any) -> str:
    payload = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _assert_sanitized_receipt(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = str(key).strip().lower().replace("-", "_")
            if normalized in _RECEIPT_SECRET_KEYS:
                raise ValueError("lifecycle receipt contains a credential-shaped field")
            _assert_sanitized_receipt(item)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _assert_sanitized_receipt(item)
        return
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.lower().startswith("bearer ") or _JWT_SHAPE.fullmatch(stripped):
            raise ValueError("lifecycle receipt contains a credential-shaped value")


def _validate_idempotency_key(value: str) -> str:
    value = (value or "").strip()
    if not value or len(value) > 200:
        raise ValueError("idempotency key must contain 1 to 200 characters")
    if value.lower().startswith("bearer ") or _JWT_SHAPE.fullmatch(value):
        raise ValueError("idempotency key must not contain credential material")
    return value


def _validate_project_name(value: str) -> str:
    value = (value or "").strip()
    if not value or len(value) > 200:
        raise ValueError("project name must contain 1 to 200 characters")
    return value


def _validate_path(value: str) -> str:
    value = (value or "").strip()
    if not value or len(value) > 512 or "\x00" in value or "\\" in value:
        raise ValueError("file path must be a safe relative POSIX path")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("file path must be a safe relative POSIX path")
    normalized = path.as_posix()
    if normalized != value:
        raise ValueError("file path must already be canonical")
    return normalized


def _validate_media_type(value: str) -> str:
    value = (value or "").strip().lower()
    if not value or len(value) > 200 or "/" not in value:
        raise ValueError("media type must be a valid type/subtype value")
    return value


def _validate_content(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("project file content must be text")
    if len(value.encode("utf-8")) > MAX_FILE_BYTES:
        raise ValueError("project file content exceeds the 1 MiB browser limit")
    return value


def _validate_role(value: str) -> str:
    if value not in PROJECT_ROLES:
        raise ValueError("role must be owner, editor, reviewer, or read_only")
    return value


def _actor_tenant_role(
    cur: Any, org_id: uuid.UUID, actor_binding_id: uuid.UUID, *, lock: bool = True,
) -> str:
    lock_clause = "FOR SHARE" if lock else ""
    cur.execute(
        "SELECT role FROM identity_bindings "
        "WHERE platform_tenant_id = %(org_id)s AND binding_id = %(binding_id)s "
        "AND status = 'active' " + lock_clause,
        {"org_id": org_id, "binding_id": actor_binding_id},
    )
    row = cur.fetchone()
    if row is None:
        raise LifecycleForbidden("actor has no active tenant identity binding")
    return str(row["role"])


def _project_row(
    cur: Any, org_id: uuid.UUID, project_id: uuid.UUID, *, lock: bool = True,
    include_deleted: bool = False,
) -> Dict[str, Any]:
    lock_clause = "FOR UPDATE" if lock else ""
    # Ordinary reads use the authoritative live view. Only archive/restore/delete
    # need the base-table timestamps and tombstones for transitions and replay.
    cur.execute(
        ("SELECT project_id, org_id, name, status, created_at, updated_at, archived_at, deleted_at "
         "FROM projects " if include_deleted else
         "SELECT project_id, org_id, name, status, created_at, updated_at "
         "FROM live_projects ")
        + "WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
        + ("AND (deleted_at IS NULL OR status='deleted') " if include_deleted else "")
        + lock_clause,
        {"org_id": org_id, "project_id": project_id},
    )
    row = cur.fetchone()
    if row is None:
        raise LifecycleUnavailable("project not found")
    return row


def _project_is_archived(cur: Any, org_id: uuid.UUID, project_id: uuid.UUID) -> bool:
    return _project_row(cur, org_id, project_id)["status"] == "archived"


def require_project_writable(
    org_id: uuid.UUID, project_id: uuid.UUID, *, cur: Any = None,
) -> None:
    """Shared archived-write gate, also usable inside the writer's transaction."""
    if cur is None:
        def operation(conn):
            with conn.cursor() as project_cursor:
                require_project_writable(org_id, project_id, cur=project_cursor)
        return run_transaction(operation, isolation="serializable")
    if _project_is_archived(cur, org_id, project_id):
        raise LifecycleConflict("project is archived")


def _project_membership_role(
    cur: Any, org_id: uuid.UUID, project_id: uuid.UUID,
    actor_binding_id: uuid.UUID,
) -> Optional[str]:
    cur.execute(
        "SELECT role FROM project_member_bindings "
        "WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
        "AND binding_id = %(binding_id)s AND status = 'active'",
        {
            "org_id": org_id,
            "project_id": project_id,
            "binding_id": actor_binding_id,
        },
    )
    row = cur.fetchone()
    return str(row["role"]) if row else None


def _require_project_role(
    cur: Any, org_id: uuid.UUID, project_id: uuid.UUID,
    actor_binding_id: uuid.UUID, *, write: bool, lock: bool = True,
    allow_archived: bool = False,
    project: Optional[Dict[str, Any]] = None,
) -> str:
    # Tenant identity proves who the actor is. It never grants authority over
    # every project in that tenant. Named-project access comes only from the
    # active project membership so revocation takes effect on the next request.
    _actor_tenant_role(cur, org_id, actor_binding_id, lock=lock)
    if write and not allow_archived:
        # Request-boundary callers already locked and read this project; reuse
        # that state rather than issuing a second project lookup.
        archived = (project.get("status") == "archived" if project is not None
                    else _project_is_archived(cur, org_id, project_id))
        if archived:
            raise LifecycleConflict("project is archived")
    member_role = _project_membership_role(
        cur, org_id, project_id, actor_binding_id,
    )
    allowed = WRITE_ROLES if write else PROJECT_ROLES
    if member_role in allowed:
        return str(member_role)
    raise LifecycleForbidden(
        "project role does not permit mutation" if write
        else "project role does not permit access"
    )


#: Bound for the one membership re-read below. It runs once per project per
#: request (review finding 4: previously up to LIST_MAX_LIMIT times on the
#: session list page before that route memoized the binding), and every
#: caller of this seam -- conversation, approval, checkpoint, execution, and
#: session routes -- gets the same fail-closed bound rather than each
#: inventing its own.
_PROJECT_ROLE_STATEMENT_TIMEOUT_MS = 3000


def require_project_role(
    org_id: uuid.UUID, project_id: uuid.UUID, actor_binding_id: uuid.UUID, *,
    write: bool,
) -> str:
    """Re-read one current project membership at a request boundary.

    Conversation, approval, checkpoint, and execution routes use this public
    seam instead of copying lifecycle SQL.  The project row and both identity
    layers are checked inside one transaction, so a revoked member cannot keep
    using a session merely because its durable row predates the revocation.
    """
    def operation(conn: Any) -> str:
        with conn.cursor() as cur:
            cur.execute(
                f"SET LOCAL statement_timeout = {int(_PROJECT_ROLE_STATEMENT_TIMEOUT_MS)}"
            )
            project = _project_row(cur, org_id, project_id, lock=write)
            return _require_project_role(
                cur, org_id, project_id, actor_binding_id,
                write=write, lock=False, project=project,
            )

    return run_transaction(operation, isolation="repeatable read")


def _target_binding_role(cur: Any, org_id: uuid.UUID, binding_id: uuid.UUID) -> str:
    cur.execute(
        "SELECT role FROM identity_bindings "
        "WHERE platform_tenant_id = %(org_id)s AND binding_id = %(binding_id)s "
        "AND status = 'active' FOR SHARE",
        {"org_id": org_id, "binding_id": binding_id},
    )
    row = cur.fetchone()
    if row is None:
        raise LifecycleUnavailable("member identity binding not found")
    return str(row["role"])


def _receipt_dict(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "receipt_id": str(row["receipt_id"]),
        "project_id": str(row["project_id"]),
        "action": row["action"],
        "input_digest": row["input_digest"],
        "created_at": row["created_at"].isoformat(),
    }


def _lock_idempotency(
    cur: Any, org_id: uuid.UUID, action: str, idempotency_key: str,
) -> None:
    """Serialize a receipt key before a server-minted project ID exists."""
    cur.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%(lock_key)s, 0))",
        {"lock_key": f"leaf-project-lifecycle:{org_id}:{action}:{idempotency_key}"},
    )


def _receipt_replay(
    cur: Any, org_id: uuid.UUID, project_id: Optional[uuid.UUID], action: str,
    idempotency_key: str, input_digest: str,
) -> Optional[Dict[str, Any]]:
    project_clause = "" if project_id is None else "AND project_id = %(project_id)s "
    cur.execute(
        "SELECT receipt_id, project_id, action, input_digest, result_json, created_at "
        "FROM project_lifecycle_receipts "
        "WHERE org_id = %(org_id)s AND action = %(action)s "
        "AND idempotency_key = %(idempotency_key)s " + project_clause + "FOR SHARE",
        {
            "org_id": org_id,
            "project_id": project_id,
            "action": action,
            "idempotency_key": idempotency_key,
        },
    )
    row = cur.fetchone()
    if row is None:
        # Existing receipts and export/clone source receipts are reads. New
        # mutations must pass the archived gate under the project lock.
        if project_id is not None and action not in {
            "project_archived", "project_restored", "project_deleted",
            "project_exported", "project_cloned",
        }:
            require_project_writable(org_id, project_id, cur=cur)
        return None
    if row["input_digest"] != input_digest:
        raise LifecycleConflict("idempotency key is already bound to another request")
    result = dict(row["result_json"])
    result["receipt"] = _receipt_dict(row)
    result["replayed"] = True
    return result


def _write_receipt(
    cur: Any, org_id: uuid.UUID, project_id: uuid.UUID,
    actor_binding_id: uuid.UUID, action: str, idempotency_key: str,
    input_digest: str, result: Dict[str, Any],
) -> Dict[str, Any]:
    _assert_sanitized_receipt(result)
    cur.execute(
        "INSERT INTO project_lifecycle_receipts "
        "(receipt_id, org_id, project_id, action, actor_binding_id, "
        " idempotency_key, input_digest, result_json) "
        "VALUES (%(receipt_id)s, %(org_id)s, %(project_id)s, %(action)s, "
        "%(actor_binding_id)s, %(idempotency_key)s, %(input_digest)s, %(result_json)s) "
        "RETURNING receipt_id, project_id, action, input_digest, result_json, created_at",
        {
            "receipt_id": new_uuid(),
            "org_id": org_id,
            "project_id": project_id,
            "action": action,
            "actor_binding_id": actor_binding_id,
            "idempotency_key": idempotency_key,
            "input_digest": input_digest,
            "result_json": Jsonb(result),
        },
    )
    row = cur.fetchone()
    response = dict(result)
    response["receipt"] = _receipt_dict(row)
    response["replayed"] = False
    return response


def _file_dict(row: Dict[str, Any], *, include_content: bool) -> Dict[str, Any]:
    item = {
        "file_id": str(row["file_id"]),
        "path": row["path"],
        "media_type": row["media_type"],
        "content_sha256": row["content_sha256"],
        "revision": int(row["revision"]),
        "updated_at": row["updated_at"].isoformat(),
    }
    if include_content:
        item["content"] = row["content"]
    return item


def _active_project_name_taken(cur: Any, org_id: uuid.UUID, name: str) -> bool:
    cur.execute(
        "SELECT 1 FROM projects WHERE org_id = %(org_id)s AND status = 'active' "
        "AND deleted_at IS NULL AND lower(btrim(name)) = lower(btrim(%(name)s)) LIMIT 1",
        {"org_id": org_id, "name": name},
    )
    return cur.fetchone() is not None


def _assert_project_name_free(cur: Any, org_id: uuid.UUID, name: str) -> None:
    # Migration 0041 enforces one active name per org with a raising trigger, so
    # an unchecked INSERT surfaces as a 500. Fail as a 409 the client can explain.
    if _active_project_name_taken(cur, org_id, name):
        raise LifecycleConflict(
            "a project with that name already exists in this workspace"
        )


def _resolve_free_project_name(cur: Any, org_id: uuid.UUID, requested: str) -> str:
    # Clone names are derived, not typed: a caller cannot pick a different one
    # (CloneDialog takes no name field), so a taken name must resolve rather
    # than fail. The receipt carries the granted name and the dialog shows it.
    if not _active_project_name_taken(cur, org_id, requested):
        return requested
    for suffix in range(2, 51):
        candidate = _validate_project_name(f"{requested} {suffix}")
        if not _active_project_name_taken(cur, org_id, candidate):
            return candidate
    raise LifecycleConflict(
        "too many projects share that name; rename the source project first"
    )


# Read optional profile fields without requiring a schema migration. Older
# bindings carry only identity keys; external_subject is never a display label.
_IDENTITY_LABEL_SQL = (
    "COALESCE(NULLIF(BTRIM(to_jsonb(b)->>'display_name'), ''), "
    "NULLIF(BTRIM(to_jsonb(b)->>'name'), ''), "
    "NULLIF(BTRIM(to_jsonb(b)->>'email'), ''), "
    "'Member ' || LEFT(b.binding_id::text, 8))"
)


DISPLAY_NAME_MAX_CHARS = 100


def normalize_display_name(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("display name must be text")
    value = value.strip()
    if not value:
        return None
    if len(value) > DISPLAY_NAME_MAX_CHARS:
        raise ValueError("A display name can be at most 100 characters.")
    if any(unicodedata.category(char) in {"Cc", "Cf"} for char in value):
        raise ValueError("display name must not contain control or format characters")
    return value


def set_identity_display_name(
    org_id: uuid.UUID, actor_binding_id: uuid.UUID, binding_id: uuid.UUID,
    display_name: Optional[str],
) -> dict:
    display_name = normalize_display_name(display_name)

    def operation(conn: Any) -> dict:
        with conn.cursor() as cur:
            if _actor_tenant_role(cur, org_id, actor_binding_id) != "owner":
                raise LifecycleForbidden("organization owner role required")
            cur.execute(
                "UPDATE identity_bindings AS b SET display_name = %(display_name)s "
                "WHERE b.platform_tenant_id = %(org_id)s "
                "AND b.binding_id = %(binding_id)s AND b.status = 'active' "
                "RETURNING b.binding_id, b.role, b.created_at, "
                + _IDENTITY_LABEL_SQL + " AS label",
                {"org_id": org_id, "binding_id": binding_id, "display_name": display_name},
            )
            row = cur.fetchone()
            if row is None:
                raise LifecycleUnavailable()
            return {
                "binding_id": str(row["binding_id"]), "label": str(row["label"]),
                "role": str(row["role"]), "created_at": row["created_at"].isoformat(),
            }

    return run_transaction(operation, isolation="serializable")


def list_org_identities(org_id: uuid.UUID) -> list[Dict[str, str]]:
    """Existing active bindings only, with a bounded, stable display order."""
    def operation(conn: Any) -> list[Dict[str, str]]:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT b.binding_id, b.role, b.created_at, " + _IDENTITY_LABEL_SQL + " AS label "
                "FROM identity_bindings b "
                "WHERE b.platform_tenant_id = %(org_id)s AND b.status = 'active' "
                "ORDER BY " + _IDENTITY_LABEL_SQL + ' COLLATE "C", b.binding_id LIMIT 200',
                {"org_id": org_id},
            )
            return [
                {"binding_id": str(row["binding_id"]), "label": row["label"],
                 "role": row["role"], "created_at": row["created_at"].isoformat()}
                for row in cur.fetchall()
            ]

    return run_transaction(
        operation, isolation="serializable", read_only=True, deferrable=True,
    )


def _member_dict(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "membership_id": str(row["membership_id"]),
        "binding_id": str(row["binding_id"]),
        "label": row.get("label") or f"Member {str(row['binding_id'])[:8]}",
        "role": row["role"],
        "status": row["status"],
        "created_at": row["created_at"].isoformat(),
        "revoked_at": row["revoked_at"].isoformat() if row["revoked_at"] else None,
    }


def _stage_template_build(
    conn: Any,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    actor_binding_id: uuid.UUID,
    template: Dict[str, Any],
    change_set_id: str,
) -> None:
    """Stage an org-scoped, project-bound customization change set for a template build."""
    from . import example_templates

    build = template["build"]
    target = build["manifest"].get("target")
    if target not in ("branch", "archicad", "revit"):
        return
    file_paths = {file["path"] for file in build["files"]}
    if not {"tool.json", "main.csx"} <= file_paths:
        return
    staged_commit, catalog_digest = example_templates.stage_digests(build["files"])
    release_id = example_templates.stage_release_id(
        template["template_id"], template["version"],
    )
    prompt = str(template["prompt"])
    request_fingerprint = hashlib.sha256(
        json.dumps(
            {"description": prompt, "target": target},
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    now_sql = (
        "to_char(clock_timestamp() AT TIME ZONE 'UTC', "
        '\'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"\')'
    )
    with conn.cursor() as cur:
        cur.execute(
            "SELECT external_subject FROM identity_bindings "
            "WHERE platform_tenant_id = %(org_id)s "
            "AND binding_id = %(binding_id)s AND status = 'active'",
            {"org_id": org_id, "binding_id": actor_binding_id},
        )
        actor_row = cur.fetchone()
        if actor_row is None or not str(actor_row["external_subject"]).strip():
            raise LifecycleUnavailable()
        author_subject = str(actor_row["external_subject"])
        cur.execute(
            "INSERT INTO customization_change_sets "
            "(change_set_id, tenant_id, idempotency_key, state, version, base_commit, "
            "staged_commit, catalog_digest, desired_platform_release, workspace_contract_digest, "
            "author_subject, change_kind, target_tool_name, request_description, "
            "request_fingerprint, tool_target, stage_attempt, stage_phase, "
            "stage_started_at, stage_finished_at) "
            "VALUES (%(change_set_id)s, %(tenant_id)s, %(idempotency_key)s, 'staged', 2, "
            "%(base_commit)s, %(staged_commit)s, %(catalog_digest)s, "
            "%(desired_platform_release)s, %(workspace_contract_digest)s, "
            "%(author_subject)s, 'create', NULL, %(request_description)s, "
            "%(request_fingerprint)s, %(tool_target)s, 1, 'staged', "
            f"{now_sql}, {now_sql})",
            {
                "change_set_id": change_set_id,
                "tenant_id": str(org_id),
                "idempotency_key": (
                    f"template-stage:{project_id}:{template['template_id']}:v{template['version']}"
                ),
                "base_commit": "0" * 40,
                "staged_commit": staged_commit,
                "catalog_digest": catalog_digest,
                "desired_platform_release": release_id,
                "workspace_contract_digest": catalog_digest,
                "author_subject": author_subject,
                "request_description": prompt,
                "request_fingerprint": request_fingerprint,
                "tool_target": target,
            },
        )
        cur.execute(
            "INSERT INTO customization_audit_events "
            "(event_id, tenant_id, change_set_id, prior_state, next_state, author_subject, "
            "base_commit, staged_commit, catalog_digest, platform_release, "
            "workspace_contract_digest, idempotency_key, result, payload_json) "
            "VALUES (%(event_id)s, %(tenant_id)s, %(change_set_id)s, 'staging', 'staged', "
            "%(author_subject)s, %(base_commit)s, %(staged_commit)s, %(catalog_digest)s, "
            "%(platform_release)s, %(workspace_contract_digest)s, %(idempotency_key)s, "
            "'ok', %(payload_json)s)",
            {
                "event_id": str(new_uuid()),
                "tenant_id": str(org_id),
                "change_set_id": change_set_id,
                "author_subject": author_subject,
                "base_commit": "0" * 40,
                "staged_commit": staged_commit,
                "catalog_digest": catalog_digest,
                "platform_release": release_id,
                "workspace_contract_digest": catalog_digest,
                "idempotency_key": f"template-staged:{change_set_id}",
                "payload_json": json.dumps(
                    {
                        "template_id": template["template_id"],
                        "template_version": template["version"],
                        "project_id": str(project_id),
                        "tool_name": build["name"],
                        "target": target,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            },
        )


def _copy_template(conn, org_id, project_id, actor_binding_id, template, digest):
    import dxf_intake
    import write_loop

    from . import project_graph_store as graph, store

    build = template["build"]
    if build is not None:
        for file in build["files"]:
            put_project_file(
                org_id, project_id, actor_binding_id, path=file["path"],
                media_type="text/plain", content=file["text"], expected_revision=0,
                idempotency_key=str(uuid.uuid5(project_id, file["path"])), conn=conn,
            )
        change_set_id = str(new_uuid())
        _stage_template_build(conn, org_id, project_id, actor_binding_id, template, change_set_id)
        store.record_project_built_tool(
            org_id, project_id, build["name"],
            {**build["manifest"], "from_template": True, "test_evidence": build["test_evidence"]},
            version="v1", source_ref=change_set_id,
            provenance={"template_id": template["template_id"], "version": template["version"]},
            conn=conn,
        )

    drawing = template["drawing"]
    source = drawing["dxf"].encode("utf-8")
    intake = json.dumps(
        dxf_intake.parse_dxf_bytes(source, source_name=drawing["filename"]),
        sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    source_sha = hashlib.sha256(source).hexdigest()
    intake_sha = hashlib.sha256(intake).hexdigest()
    drawing_id = new_uuid()

    def publish_blobs():
        backend = write_loop.upload_backend_for_tenant(str(org_id))
        backend.put_if_absent_or_verify(
            graph.publication_source_key(org_id, project_id, drawing_id, source_sha), source,
        )
        backend.put_if_absent_or_verify(
            graph.publication_intake_key(org_id, project_id, drawing_id, intake_sha), intake,
        )

    graph.publish_initial_version(
        org_id, project_id, drawing_id, actor_binding_id=actor_binding_id,
        request_id=new_uuid(), source_sha256=source_sha, intake_sha256=intake_sha,
        parameters_sha256=digest, conn=conn, before_new=publish_blobs,
    )
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE drawing_artifacts SET name=%s WHERE org_id=%s AND project_id=%s AND drawing_id=%s",
            (drawing["filename"], org_id, project_id, drawing_id),
        )


def create_canonical_project(
    org_id: uuid.UUID, actor_binding_id: uuid.UUID, *, name: str, idempotency_key: str,
    template: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    from . import store

    key = _validate_idempotency_key(idempotency_key)
    inputs = {"name": name, "profile": "postgres_canonical"}
    if template is not None:
        inputs.update(template_id=template["template_id"], version=template["version"],
                      actor_binding_id=str(actor_binding_id))
    digest = _canonical_digest(inputs)

    def operation(conn: Any) -> Dict[str, Any]:
        with conn.cursor() as cur:
            if _actor_tenant_role(cur, org_id, actor_binding_id) not in WRITE_ROLES:
                raise LifecycleForbidden("tenant role does not permit project creation")
            _lock_idempotency(cur, org_id, "project_created", key)
            replay = _receipt_replay(cur, org_id, None, "project_created", key, digest)
            if replay is not None:
                return replay
            granted_name = name
            if template is not None:
                suffix = 2
                while _active_project_name_taken(cur, org_id, granted_name):
                    granted_name = _validate_project_name(f"{name} ({suffix})")
                    suffix += 1
            # Commit the project and creator membership with the receipt.
            with use_store_connection(conn):
                try:
                    project, created = store.get_or_create_project(
                        org_id, granted_name, authority_mode="postgres_canonical",
                        creator_binding_id=actor_binding_id,
                    )
                except ValueError as exc:
                    raise LifecycleConflict(str(exc)) from exc
                except PermissionError as exc:
                    raise LifecycleForbidden(str(exc)) from exc
            if template is not None:
                if not created:
                    raise SerializationFailure("template project name raced another create")
                _copy_template(conn, org_id, project.project_id, actor_binding_id, template, digest)
            return _write_receipt(
                cur, org_id, project.project_id, actor_binding_id, "project_created",
                key, digest, {"project": project.to_dict(), "created": created},
            )

    if template is not None:
        def copy_transaction(conn):
            try:
                return operation(conn)
            except UniqueViolation as exc:
                # A serializable waiter can have a snapshot from before the key lock.
                if exc.diag.constraint_name == "project_lifecycle_receipts_create_idempotency":
                    raise SerializationFailure("retry with the committed create receipt") from exc
                raise

        return run_transaction(copy_transaction, isolation="serializable")

    # A waiter must see the winning transaction's receipt after acquiring the lock.
    return run_transaction(operation, isolation="read committed")


def create_blank_project(
    org_id: uuid.UUID, actor_binding_id: uuid.UUID, *, name: str,
    idempotency_key: str,
) -> Dict[str, Any]:
    name = _validate_project_name(name)
    idempotency_key = _validate_idempotency_key(idempotency_key)
    input_digest = _canonical_digest({"name": name, "profile": "blank_browser"})

    def operation(conn: Any) -> Dict[str, Any]:
        with conn.cursor() as cur:
            tenant_role = _actor_tenant_role(cur, org_id, actor_binding_id)
            if tenant_role not in WRITE_ROLES:
                raise LifecycleForbidden("tenant role does not permit project creation")
            _lock_idempotency(cur, org_id, "project_created", idempotency_key)
            replay = _receipt_replay(
                cur, org_id, None, "project_created", idempotency_key, input_digest,
            )
            if replay is not None:
                return replay
            _assert_project_name_free(cur, org_id, name)
            project_id = new_uuid()
            cur.execute(
                "INSERT INTO projects (project_id, org_id, name) "
                "VALUES (%(project_id)s, %(org_id)s, %(name)s)",
                {"project_id": project_id, "org_id": org_id, "name": name},
            )
            cur.execute(
                "INSERT INTO project_authority_modes "
                "(org_id, project_id, authority_mode, selected_by) "
                "VALUES (%(org_id)s, %(project_id)s, 'postgres_canonical', 'server')",
                {"org_id": org_id, "project_id": project_id},
            )
            cur.execute(
                "INSERT INTO project_member_bindings "
                "(membership_id, org_id, project_id, binding_id, role, invited_by_binding_id) "
                "VALUES (%(membership_id)s, %(org_id)s, %(project_id)s, "
                "%(binding_id)s, %(role)s, %(binding_id)s)",
                {
                    "membership_id": new_uuid(),
                    "org_id": org_id,
                    "project_id": project_id,
                    "binding_id": actor_binding_id,
                    "role": tenant_role,
                },
            )
            result = {
                "project": {
                    "project_id": str(project_id),
                    "name": name,
                    "status": "active",
                    "profile": "blank_browser",
                },
            }
            return _write_receipt(
                cur, org_id, project_id, actor_binding_id, "project_created",
                idempotency_key, input_digest, result,
            )

    return run_transaction(operation, isolation="serializable")


def project_snapshot(
    org_id: uuid.UUID, project_id: uuid.UUID, actor_binding_id: uuid.UUID,
) -> Dict[str, Any]:
    def operation(conn: Any) -> Dict[str, Any]:
        with conn.cursor() as cur:
            project = _project_row(cur, org_id, project_id, lock=False)
            viewer_role = _require_project_role(
                cur, org_id, project_id, actor_binding_id, write=False, lock=False,
            )
            cur.execute(
                "SELECT m.membership_id, m.binding_id, m.role, m.status, "
                "m.created_at, m.revoked_at, " + _IDENTITY_LABEL_SQL + " AS label "
                "FROM project_member_bindings m JOIN identity_bindings b "
                "ON b.binding_id = m.binding_id AND b.platform_tenant_id = m.org_id "
                "WHERE m.org_id = %(org_id)s "
                "AND m.project_id = %(project_id)s AND m.status = 'active' "
                "ORDER BY m.created_at, m.membership_id",
                {"org_id": org_id, "project_id": project_id},
            )
            members = [_member_dict(row) for row in cur.fetchall()]
            cur.execute(
                "SELECT file_id, path, media_type, content, content_sha256, revision, updated_at "
                "FROM project_files WHERE org_id = %(org_id)s "
                "AND project_id = %(project_id)s ORDER BY path",
                {"org_id": org_id, "project_id": project_id},
            )
            files = [_file_dict(row, include_content=True) for row in cur.fetchall()]
            cur.execute(
                "SELECT receipt_id, project_id, action, input_digest, created_at "
                "FROM project_lifecycle_receipts WHERE org_id = %(org_id)s "
                "AND project_id = %(project_id)s ORDER BY created_at, receipt_id",
                {"org_id": org_id, "project_id": project_id},
            )
            receipts = [_receipt_dict(row) for row in cur.fetchall()]
            # The caller's own identity, server-derived. A browser cannot know
            # its actor binding id (nothing echoes it), so without this the
            # client can only guess which roster row is "you" - and guessing is
            # exactly what the role matrix must never do.
            viewer_binding = str(actor_binding_id)
            viewer_row = next(
                (m for m in members if m["binding_id"] == viewer_binding), None,
            )
            viewer = {
                "binding_id": viewer_binding,
                "membership_id": viewer_row["membership_id"] if viewer_row else None,
                "role": viewer_role,
                "can_invite": viewer_role in WRITE_ROLES,
                "can_manage": viewer_role in WRITE_ROLES,
                "can_label_identities": _actor_tenant_role(
                    cur, org_id, actor_binding_id, lock=False,
                ) == "owner",
            }
            return {
                "project": {
                    "project_id": str(project["project_id"]),
                    "org_id": str(org_id),
                    "name": project["name"],
                    "status": project["status"],
                    "profile": "blank_browser",
                },
                "viewer": viewer,
                "members": members,
                "files": files,
                "receipts": receipts,
            }

    return run_transaction(
        operation, isolation="serializable", read_only=True,
        deferrable=True,
    )


def _require_other_project_owner(
    cur: Any, org_id: uuid.UUID, project_id: uuid.UUID, membership_id: uuid.UUID,
) -> None:
    cur.execute(
        "SELECT membership_id FROM project_member_bindings "
        "WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
        "AND membership_id <> %(membership_id)s AND role = 'owner' "
        "AND status = 'active' FOR UPDATE",
        {"org_id": org_id, "project_id": project_id, "membership_id": membership_id},
    )
    if not cur.fetchall():
        raise LifecycleConflict("a project must keep at least one owner")


def invite_project_member(
    org_id: uuid.UUID, project_id: uuid.UUID, actor_binding_id: uuid.UUID, *,
    member_binding_id: uuid.UUID, role: str, idempotency_key: str,
) -> Dict[str, Any]:
    role = _validate_role(role)
    idempotency_key = _validate_idempotency_key(idempotency_key)
    input_digest = _canonical_digest(
        {"member_binding_id": str(member_binding_id), "role": role},
    )

    def operation(conn: Any) -> Dict[str, Any]:
        with conn.cursor() as cur:
            _project_row(cur, org_id, project_id)
            actor_role = _require_project_role(
                cur, org_id, project_id, actor_binding_id, write=True, allow_archived=True,
            )
            replay = _receipt_replay(
                cur, org_id, project_id, "member_invited", idempotency_key,
                input_digest,
            )
            if replay is not None:
                return replay
            _target_binding_role(cur, org_id, member_binding_id)
            tenant_role = _actor_tenant_role(cur, org_id, actor_binding_id)
            owner_authority = actor_role == "owner" or tenant_role == "owner"
            if not owner_authority and role in WRITE_ROLES:
                raise LifecycleForbidden("only an owner may grant owner or editor access")
            cur.execute(
                "SELECT membership_id, role FROM project_member_bindings "
                "WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
                "AND binding_id = %(binding_id)s AND status = 'active' FOR UPDATE",
                {
                    "org_id": org_id,
                    "project_id": project_id,
                    "binding_id": member_binding_id,
                },
            )
            existing = cur.fetchone()
            if existing is not None:
                if not owner_authority and existing["role"] in WRITE_ROLES:
                    raise LifecycleForbidden("only an owner may change owner or editor access")
                if existing["role"] == "owner" and role != "owner":
                    _require_other_project_owner(
                        cur, org_id, project_id, existing["membership_id"],
                    )
            if existing is None:
                membership_id = new_uuid()
                cur.execute(
                    "INSERT INTO project_member_bindings "
                    "(membership_id, org_id, project_id, binding_id, role, "
                    " invited_by_binding_id) VALUES "
                    "(%(membership_id)s, %(org_id)s, %(project_id)s, %(binding_id)s, "
                    " %(role)s, %(actor_binding_id)s)",
                    {
                        "membership_id": membership_id,
                        "org_id": org_id,
                        "project_id": project_id,
                        "binding_id": member_binding_id,
                        "role": role,
                        "actor_binding_id": actor_binding_id,
                    },
                )
            else:
                membership_id = existing["membership_id"]
                if existing["role"] != role:
                    cur.execute(
                        "UPDATE project_member_bindings SET role = %(role)s "
                        "WHERE membership_id = %(membership_id)s",
                        {"role": role, "membership_id": membership_id},
                    )
            result = {
                "member": {
                    "membership_id": str(membership_id),
                    "binding_id": str(member_binding_id),
                    "role": role,
                    "status": "active",
                },
            }
            return _write_receipt(
                cur, org_id, project_id, actor_binding_id, "member_invited",
                idempotency_key, input_digest, result,
            )

    return run_transaction(operation, isolation="serializable")


def revoke_project_member(
    org_id: uuid.UUID, project_id: uuid.UUID, actor_binding_id: uuid.UUID, *,
    membership_id: uuid.UUID, idempotency_key: str,
) -> Dict[str, Any]:
    idempotency_key = _validate_idempotency_key(idempotency_key)
    input_digest = _canonical_digest({"membership_id": str(membership_id)})

    def operation(conn: Any) -> Dict[str, Any]:
        with conn.cursor() as cur:
            _project_row(cur, org_id, project_id)
            actor_role = _require_project_role(
                cur, org_id, project_id, actor_binding_id, write=True, allow_archived=True,
            )
            replay = _receipt_replay(
                cur, org_id, project_id, "member_revoked", idempotency_key,
                input_digest,
            )
            if replay is not None:
                return replay
            cur.execute(
                "SELECT membership_id, binding_id, role, status "
                "FROM project_member_bindings WHERE org_id = %(org_id)s "
                "AND project_id = %(project_id)s AND membership_id = %(membership_id)s "
                "FOR UPDATE",
                {
                    "org_id": org_id,
                    "project_id": project_id,
                    "membership_id": membership_id,
                },
            )
            member = cur.fetchone()
            if member is None:
                raise LifecycleUnavailable("project member not found")
            tenant_role = _actor_tenant_role(cur, org_id, actor_binding_id)
            owner_authority = actor_role == "owner" or tenant_role == "owner"
            if not owner_authority and member["role"] in WRITE_ROLES:
                raise LifecycleForbidden("only an owner may revoke owner or editor access")
            if member["status"] == "active":
                if member["role"] == "owner":
                    _require_other_project_owner(cur, org_id, project_id, membership_id)
                cur.execute(
                    "UPDATE project_member_bindings SET status = 'revoked', revoked_at = NOW() "
                    "WHERE membership_id = %(membership_id)s",
                    {"membership_id": membership_id},
                )
            result = {
                "member": {
                    "membership_id": str(membership_id),
                    "binding_id": str(member["binding_id"]),
                    "role": member["role"],
                    "status": "revoked",
                },
            }
            return _write_receipt(
                cur, org_id, project_id, actor_binding_id, "member_revoked",
                idempotency_key, input_digest, result,
            )

    return run_transaction(operation, isolation="serializable")


PLUGIN_SOURCE_PATH = "studio/imported-plugin-v1.json"


def get_plugin_source_revision(
    org_id: uuid.UUID, project_id: uuid.UUID, actor_binding_id: uuid.UUID,
) -> Optional[int]:
    """Only disclose the current save number to a verified project member."""
    def operation(conn: Any) -> Optional[int]:
        with conn.cursor() as cur:
            _project_row(cur, org_id, project_id, lock=False)
            _require_project_role(
                cur, org_id, project_id, actor_binding_id, write=False, lock=False,
            )
            cur.execute(
                "SELECT revision FROM project_files WHERE org_id = %s "
                "AND project_id = %s AND path = %s",
                (org_id, project_id, PLUGIN_SOURCE_PATH),
            )
            row = cur.fetchone()
            return int(row["revision"]) if row else None

    return run_transaction(
        operation, isolation="serializable", read_only=True, deferrable=True,
    )


def get_project_file_by_path(
    org_id: uuid.UUID, project_id: uuid.UUID, actor_binding_id: uuid.UUID, *,
    path: str, history_file: Optional[uuid.UUID] = None,
    history_revision: Optional[int] = None,
) -> Dict[str, Any]:
    path = _validate_path(path)
    if history_revision is not None or history_file is not None:
        if (path != PLUGIN_SOURCE_PATH or history_file is None
                or type(history_revision) is not int or history_revision < 1):
            raise ValueError("Specify a plugin file and revision together")

    def operation(conn: Any) -> Dict[str, Any]:
        with conn.cursor() as cur:
            _project_row(cur, org_id, project_id, lock=False)
            role = _require_project_role(
                cur, org_id, project_id, actor_binding_id, write=False, lock=False,
            )
            scope = {"org_id": org_id, "project_id": project_id, "path": path}
            if history_revision is not None:
                cur.execute(
                    "SELECT f.file_id, f.path, f.media_type, h->>'content' AS content, "
                    "h->>'content_sha256' AS content_sha256, (h->>'revision')::int AS revision, "
                    "(h->>'updated_at')::timestamptz AS updated_at "
                    "FROM project_files f CROSS JOIN LATERAL unnest(f.plugin_history) AS t(h) "
                    "WHERE f.org_id = %(org_id)s AND f.project_id = %(project_id)s "
                    "AND f.path = %(path)s AND f.file_id = %(file_id)s "
                    "AND (h->>'revision')::int = %(revision)s",
                    {**scope, "file_id": history_file, "revision": history_revision},
                )
            else:
                cur.execute(
                    "SELECT file_id, path, media_type, content, content_sha256, revision, updated_at, "
                    "ARRAY(SELECT (h->>'revision')::int FROM unnest(plugin_history) AS t(h)) "
                    "AS prior_revisions FROM project_files WHERE org_id = %(org_id)s "
                    "AND project_id = %(project_id)s AND path = %(path)s",
                    scope,
                )
            row = cur.fetchone()
            item = _file_dict(row, include_content=True) if row else None
            if item and path == PLUGIN_SOURCE_PATH and history_revision is None:
                item["prior_revisions"] = row["prior_revisions"]
            return {
                "organization_id": str(org_id),
                "project_id": str(project_id),
                "can_write": role in WRITE_ROLES,
                "file": item,
            }

    return run_transaction(
        operation, isolation="serializable", read_only=True, deferrable=True,
    )


def put_project_file(
    org_id: uuid.UUID, project_id: uuid.UUID, actor_binding_id: uuid.UUID, *,
    path: str, media_type: str, content: str, idempotency_key: str,
    expected_revision: Optional[int] = None,
    expected_file_id: Optional[uuid.UUID] = None,
    conn: Optional[Any] = None,
) -> Dict[str, Any]:
    if expected_file_id is not None and not expected_revision:
        raise ValueError("Specify a positive revision with a file identity")
    if expected_revision is not None and (
        type(expected_revision) is not int or not 0 <= expected_revision <= 2147483646
    ):
        raise ValueError("expected_revision must be an integer from 0 to 2147483646 or null")
    path = _validate_path(path)
    media_type = _validate_media_type(media_type)
    content = _validate_content(content)
    idempotency_key = _validate_idempotency_key(idempotency_key)
    content_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
    digest_input = {"path": path, "media_type": media_type, "content_sha256": content_sha256}
    if expected_revision is not None:
        digest_input["expected_revision"] = expected_revision
    if expected_file_id is not None:
        digest_input["expected_file_id"] = str(expected_file_id)
    input_digest = _canonical_digest(digest_input)

    def operation(conn: Any) -> Dict[str, Any]:
        with conn.cursor() as cur:
            _project_row(cur, org_id, project_id)
            _require_project_role(
                cur, org_id, project_id, actor_binding_id, write=True, allow_archived=True,
            )
            replay = _receipt_replay(
                cur, org_id, project_id, "file_put", idempotency_key, input_digest,
            )
            if replay is not None:
                return replay
            if expected_revision is not None:
                cur.execute(
                    "SELECT file_id, revision FROM project_files WHERE org_id = %(org_id)s "
                    "AND project_id = %(project_id)s AND path = %(path)s",
                    {"org_id": org_id, "project_id": project_id, "path": path},
                )
                existing = cur.fetchone()
                revision = int(existing["revision"]) if existing else 0
                if revision != expected_revision or (
                    expected_file_id is not None and existing["file_id"] != expected_file_id
                ):
                    raise LifecycleConflict("project_file_revision_conflict")
            cur.execute(
                "INSERT INTO project_files "
                "(file_id, org_id, project_id, path, media_type, content, "
                " content_sha256, created_by_binding_id) "
                "VALUES (%(file_id)s, %(org_id)s, %(project_id)s, %(path)s, "
                "%(media_type)s, %(content)s, %(content_sha256)s, %(actor_binding_id)s) "
                "ON CONFLICT ON CONSTRAINT project_files_scope_path_unique DO UPDATE SET "
                "media_type = EXCLUDED.media_type, content = EXCLUDED.content, "
                # Keep the outgoing source on the same row. Deletion erases its history
                # and cloning copies only the current contents, never discarded code.
                "plugin_history = CASE WHEN project_files.path = %(plugin_path)s "
                "AND project_files.content_sha256 IS DISTINCT FROM EXCLUDED.content_sha256 THEN "
                "array_prepend(jsonb_build_object('revision', project_files.revision, "
                "'updated_at', project_files.updated_at, 'content', project_files.content, "
                "'content_sha256', project_files.content_sha256), project_files.plugin_history[1:9]) "
                "ELSE project_files.plugin_history END, "
                "content_sha256 = EXCLUDED.content_sha256, revision = project_files.revision + 1, "
                "updated_at = NOW() "
                "RETURNING file_id, path, media_type, content, content_sha256, revision, updated_at",
                {
                    "plugin_path": PLUGIN_SOURCE_PATH,
                    "file_id": new_uuid(),
                    "org_id": org_id,
                    "project_id": project_id,
                    "path": path,
                    "media_type": media_type,
                    "content": content,
                    "content_sha256": content_sha256,
                    "actor_binding_id": actor_binding_id,
                },
            )
            result = {"file": _file_dict(cur.fetchone(), include_content=False)}
            if path == PLUGIN_SOURCE_PATH:
                result["history_enabled"] = True
            return _write_receipt(
                cur, org_id, project_id, actor_binding_id, "file_put",
                idempotency_key, input_digest, result,
            )

    return operation(conn) if conn is not None else run_transaction(operation, isolation="serializable")


def delete_project_file(
    org_id: uuid.UUID, project_id: uuid.UUID, actor_binding_id: uuid.UUID, *,
    file_id: uuid.UUID, idempotency_key: str,
) -> Dict[str, Any]:
    idempotency_key = _validate_idempotency_key(idempotency_key)
    input_digest = _canonical_digest({"file_id": str(file_id)})

    def operation(conn: Any) -> Dict[str, Any]:
        with conn.cursor() as cur:
            _project_row(cur, org_id, project_id)
            _require_project_role(
                cur, org_id, project_id, actor_binding_id, write=True, allow_archived=True,
            )
            replay = _receipt_replay(
                cur, org_id, project_id, "file_deleted", idempotency_key,
                input_digest,
            )
            if replay is not None:
                return replay
            cur.execute(
                "DELETE FROM project_files WHERE org_id = %(org_id)s "
                "AND project_id = %(project_id)s AND file_id = %(file_id)s "
                "RETURNING path, content_sha256",
                {"org_id": org_id, "project_id": project_id, "file_id": file_id},
            )
            row = cur.fetchone()
            if row is None:
                raise LifecycleUnavailable("project file not found")
            result = {
                "file": {
                    "file_id": str(file_id),
                    "path": row["path"],
                    "content_sha256": row["content_sha256"],
                    "status": "deleted",
                },
            }
            return _write_receipt(
                cur, org_id, project_id, actor_binding_id, "file_deleted",
                idempotency_key, input_digest, result,
            )

    return run_transaction(operation, isolation="serializable")


def clone_project(
    org_id: uuid.UUID, project_id: uuid.UUID, actor_binding_id: uuid.UUID, *,
    name: str, idempotency_key: str,
) -> Dict[str, Any]:
    name = _validate_project_name(name)
    idempotency_key = _validate_idempotency_key(idempotency_key)
    input_digest = _canonical_digest({"source_project_id": str(project_id), "name": name})

    def operation(conn: Any) -> Dict[str, Any]:
        with conn.cursor() as cur:
            _project_row(cur, org_id, project_id)
            actor_role = _require_project_role(
                cur, org_id, project_id, actor_binding_id, write=False,
            )
            if actor_role not in WRITE_ROLES:
                raise LifecycleForbidden("project role does not permit cloning")
            replay = _receipt_replay(
                cur, org_id, project_id, "project_cloned", idempotency_key,
                input_digest,
            )
            if replay is not None:
                return replay
            # Distinct binding, never a rebind of `name`: assigning the closed-over
            # name inside this closure makes it local and the read above it raises
            # UnboundLocalError.
            granted_name = _resolve_free_project_name(cur, org_id, name)
            target_project_id = new_uuid()
            cur.execute(
                "INSERT INTO projects (project_id, org_id, name) "
                "VALUES (%(project_id)s, %(org_id)s, %(name)s)",
                {"project_id": target_project_id, "org_id": org_id, "name": granted_name},
            )
            cur.execute(
                "INSERT INTO project_authority_modes "
                "(org_id, project_id, authority_mode, selected_by) "
                "SELECT %(org_id)s, %(target_project_id)s, "
                "COALESCE((SELECT authority_mode FROM live_project_authority_modes "
                "WHERE org_id = %(org_id)s AND project_id = %(source_project_id)s), "
                "'postgres_canonical'), 'server'",
                {
                    "org_id": org_id,
                    "source_project_id": project_id,
                    "target_project_id": target_project_id,
                },
            )
            cur.execute(
                "INSERT INTO project_member_bindings "
                "(membership_id, org_id, project_id, binding_id, role, invited_by_binding_id) "
                "VALUES (%(membership_id)s, %(org_id)s, %(project_id)s, "
                "%(binding_id)s, %(role)s, %(binding_id)s)",
                {
                    "membership_id": new_uuid(),
                    "org_id": org_id,
                    "project_id": target_project_id,
                    "binding_id": actor_binding_id,
                    "role": actor_role,
                },
            )
            cur.execute(
                "INSERT INTO project_files "
                "(file_id, org_id, project_id, path, media_type, content, "
                " content_sha256, revision, created_by_binding_id) "
                "SELECT gen_random_uuid(), org_id, %(target_project_id)s, path, "
                "media_type, content, content_sha256, revision, %(actor_binding_id)s "
                "FROM project_files WHERE org_id = %(org_id)s "
                "AND project_id = %(source_project_id)s",
                {
                    "org_id": org_id,
                    "source_project_id": project_id,
                    "target_project_id": target_project_id,
                    "actor_binding_id": actor_binding_id,
                },
            )
            copied_files = int(cur.rowcount)
            result = {
                "project": {
                    "project_id": str(target_project_id),
                    # The GRANTED name, which may carry a collision suffix. The
                    # dialog renders receipt.name, so the user sees what landed.
                    "name": granted_name,
                    "status": "active",
                    "profile": "blank_browser",
                },
                "source_project_id": str(project_id),
                "copied_file_count": copied_files,
            }
            return _write_receipt(
                cur, org_id, project_id, actor_binding_id, "project_cloned",
                idempotency_key, input_digest, result,
            )

    return run_transaction(operation, isolation="serializable")


def export_project(
    org_id: uuid.UUID, project_id: uuid.UUID, actor_binding_id: uuid.UUID, *,
    idempotency_key: str,
) -> Dict[str, Any]:
    idempotency_key = _validate_idempotency_key(idempotency_key)

    def operation(conn: Any) -> Dict[str, Any]:
        with conn.cursor() as cur:
            project = _project_row(cur, org_id, project_id)
            _require_project_role(
                cur, org_id, project_id, actor_binding_id, write=False,
            )
            cur.execute(
                "SELECT file_id, path, media_type, content, content_sha256, revision, updated_at "
                "FROM project_files WHERE org_id = %(org_id)s "
                "AND project_id = %(project_id)s ORDER BY path",
                {"org_id": org_id, "project_id": project_id},
            )
            files = [_file_dict(row, include_content=True) for row in cur.fetchall()]
            cur.execute(
                "SELECT membership_id, binding_id, role, status, created_at, revoked_at "
                "FROM project_member_bindings WHERE org_id = %(org_id)s "
                "AND project_id = %(project_id)s AND status = 'active' "
                "ORDER BY created_at, membership_id",
                {"org_id": org_id, "project_id": project_id},
            )
            members = [_member_dict(row) for row in cur.fetchall()]
            export = {
                "schema": "leaf.project-export.v1",
                "project": {
                    "project_id": str(project_id),
                    "name": project["name"],
                    "profile": "blank_browser",
                },
                "files": files,
                "members": members,
            }
            export_sha256 = _canonical_digest(export)
            replay = _receipt_replay(
                cur, org_id, project_id, "project_exported", idempotency_key,
                export_sha256,
            )
            if replay is not None:
                replay["export"] = export
                return replay
            result = {
                "export_sha256": export_sha256,
                "file_count": len(files),
                "member_count": len(members),
            }
            response = _write_receipt(
                cur, org_id, project_id, actor_binding_id, "project_exported",
                idempotency_key, export_sha256, result,
            )
            response["export"] = export
            return response

    return run_transaction(operation, isolation="serializable")


def rename_project(
    org_id: uuid.UUID, project_id: uuid.UUID, actor_binding_id: uuid.UUID, *,
    name: str, idempotency_key: str,
) -> Dict[str, Any]:
    """Change only a live project's name. Its id and everything it owns stay as they are."""
    idempotency_key = _validate_idempotency_key(idempotency_key)
    name = _validate_project_name(name)
    input_digest = _canonical_digest({"project_id": str(project_id), "name": name})

    def operation(conn: Any) -> Dict[str, Any]:
        with conn.cursor() as cur:
            project = _project_row(cur, org_id, project_id)
            _require_project_role(
                cur, org_id, project_id, actor_binding_id, write=True, allow_archived=True,
            )
            replay = _receipt_replay(
                cur, org_id, project_id, "project_renamed", idempotency_key,
                input_digest,
            )
            if replay is not None:
                return replay
            previous = project["name"]
            if previous != name:
                # Another live project holding the normalized name refuses; this
                # project's own name (a change of case or spacing) does not.
                cur.execute(
                    "SELECT 1 FROM projects WHERE org_id = %(org_id)s AND status = 'active' "
                    "AND deleted_at IS NULL AND project_id <> %(project_id)s "
                    "AND lower(btrim(name)) = lower(btrim(%(name)s)) LIMIT 1",
                    {"org_id": org_id, "project_id": project_id, "name": name},
                )
                if cur.fetchone() is not None:
                    raise LifecycleConflict(
                        "a project with that name already exists in this workspace"
                    )
                cur.execute(
                    "UPDATE projects SET name = %(name)s, updated_at = NOW() "
                    "WHERE org_id = %(org_id)s AND project_id = %(project_id)s",
                    {"org_id": org_id, "project_id": project_id, "name": name},
                )
            result = {
                "project_id": str(project_id),
                "status": "renamed",
                "name": name,
                "previous_name": previous,
            }
            return _write_receipt(
                cur, org_id, project_id, actor_binding_id, "project_renamed",
                idempotency_key, input_digest, result,
            )

    return run_transaction(operation, isolation="serializable")


def reset_project(
    org_id: uuid.UUID, project_id: uuid.UUID, actor_binding_id: uuid.UUID, *,
    idempotency_key: str,
) -> Dict[str, Any]:
    idempotency_key = _validate_idempotency_key(idempotency_key)
    input_digest = _canonical_digest({"project_id": str(project_id), "scope": "browser_files"})

    def operation(conn: Any) -> Dict[str, Any]:
        with conn.cursor() as cur:
            _project_row(cur, org_id, project_id)
            actor_role = _require_project_role(
                cur, org_id, project_id, actor_binding_id, write=True, allow_archived=True,
            )
            tenant_role = _actor_tenant_role(cur, org_id, actor_binding_id)
            if actor_role != "owner" and tenant_role != "owner":
                raise LifecycleForbidden("only an owner may reset a project")
            replay = _receipt_replay(
                cur, org_id, project_id, "project_reset", idempotency_key,
                input_digest,
            )
            if replay is not None:
                return replay
            cur.execute(
                "DELETE FROM project_files WHERE org_id = %(org_id)s "
                "AND project_id = %(project_id)s RETURNING content_sha256",
                {"org_id": org_id, "project_id": project_id},
            )
            deleted_digests = sorted(row["content_sha256"] for row in cur.fetchall())
            result = {
                "project_id": str(project_id),
                "status": "reset",
                "deleted_file_count": len(deleted_digests),
                "deleted_content_digest": _canonical_digest(deleted_digests),
            }
            return _write_receipt(
                cur, org_id, project_id, actor_binding_id, "project_reset",
                idempotency_key, input_digest, result,
            )

    return run_transaction(operation, isolation="serializable")


def _require_archive_owner(cur, org_id, project_id, actor_binding_id, *, include_revoked=False):
    tenant_role = _actor_tenant_role(cur, org_id, actor_binding_id)
    if tenant_role == "admin":
        return
    member_role = _project_membership_role(cur, org_id, project_id, actor_binding_id)
    if member_role == "owner":
        return
    if include_revoked:
        # Delete replay may inspect a lifecycle tombstone as well as live rows;
        # only an owner revoked at that exact deletion can authorize it.
        cur.execute(
            "SELECT 1 FROM project_member_bindings m JOIN projects p "
            "ON p.org_id=m.org_id AND p.project_id=m.project_id "
            "WHERE m.org_id=%s AND m.project_id=%s AND m.binding_id=%s "
            "AND (p.deleted_at IS NULL OR p.status='deleted') "
            "AND m.role='owner' AND m.status='revoked' AND m.revoked_at=p.deleted_at",
            (org_id, project_id, actor_binding_id),
        )
        if cur.fetchone() is not None:
            return
    raise LifecycleForbidden("project owner required")


def archive_project(org_id, project_id, actor_binding_id, *, idempotency_key):
    return _archive_transition(org_id, project_id, actor_binding_id,
                               idempotency_key=idempotency_key, restore=False)


def restore_project(org_id, project_id, actor_binding_id, *, idempotency_key):
    return _archive_transition(org_id, project_id, actor_binding_id,
                               idempotency_key=idempotency_key, restore=True)


def _archive_transition(org_id, project_id, actor_binding_id, *, idempotency_key, restore):
    idempotency_key = _validate_idempotency_key(idempotency_key)
    action = "project_restored" if restore else "project_archived"
    input_digest = _canonical_digest({"project_id": str(project_id)})

    def operation(conn):
        with conn.cursor() as cur:
            project = _project_row(cur, org_id, project_id, include_deleted=True)
            _require_archive_owner(cur, org_id, project_id, actor_binding_id,
                                   include_revoked=project["status"] == "deleted")
            replay = _receipt_replay(cur, org_id, project_id, action, idempotency_key, input_digest)
            if replay is not None:
                return replay
            if project["status"] == "deleted" or project["deleted_at"] is not None:
                # Deleted tombstones stay visible only to these state transitions.
                raise LifecycleConflict("project is deleted")
            args = {"org_id": org_id, "project_id": project_id}
            if restore:
                if project["status"] != "archived":
                    raise LifecycleConflict("project is not archived")
                cur.execute("SELECT NOW() AS observed_at")
                if (project["archived_at"] is None or
                        cur.fetchone()["observed_at"] > project["archived_at"] + timedelta(days=30)):
                    raise LifecycleConflict("restore window expired")
                if _active_project_name_taken(cur, org_id, project["name"]):
                    raise LifecycleConflict("an active project already uses this name")
                cur.execute(
                    "UPDATE projects SET status='active', archived_at=NULL, updated_at=NOW() "
                    "WHERE org_id=%(org_id)s AND project_id=%(project_id)s", args)
                result = {"project_id": str(project_id), "status": "active", "archived_at": None,
                          "restore_until": None}
            else:
                if project["status"] != "active":
                    raise LifecycleConflict("project is already archived")
                cur.execute(
                    "SELECT EXISTS (SELECT 1 FROM project_drawing_checkouts "
                    "WHERE org_id=%(org_id)s AND project_id=%(project_id)s "
                    "AND holder IS NOT NULL AND expires_at > NOW()) AS checkout, "
                    "EXISTS (SELECT 1 FROM jobs WHERE org_id=%(org_id)s "
                    "AND project_id=%(project_id)s AND status IN ('queued','running')) "
                    "OR EXISTS (SELECT 1 FROM async_jobs WHERE tenant_id=%(org_id)s::text "
                    "AND project_id=%(project_id)s::text AND status IN ('submitted','running')) AS job",
                    args)
                blockers = cur.fetchone()
                names = [name for name in ("checkout", "job") if blockers[name]]
                if names:
                    raise LifecycleConflict("archive blocked by active " + ", ".join(names))
                cur.execute(
                    "UPDATE projects SET status='archived', archived_at=NOW(), updated_at=NOW() "
                    "WHERE org_id=%(org_id)s AND project_id=%(project_id)s RETURNING archived_at", args)
                archived_at = cur.fetchone()["archived_at"]
                result = {"project_id": str(project_id), "status": "archived",
                          "archived_at": archived_at.isoformat(),
                          "restore_until": (archived_at + timedelta(days=30)).isoformat()}
            return _write_receipt(cur, org_id, project_id, actor_binding_id, action,
                                  idempotency_key, input_digest, result)
    return run_transaction(operation, isolation="serializable")


def _queue_project_artifacts(cur, org_id, project_id):
    """Queue proven project publication objects, never account uploads or materials.

    Imported sources belong to the account store, not the importing project.
    Material objects are content addressed and remain owned by that shared store.
    Publication provenance pins the SHA of each immutable project object.
    """
    # Only drawing publications have proven DB inventory; uninventoried objects are never deleted.
    cur.execute("SELECT oss_object, intake_ref, provenance FROM drawing_versions "
                "WHERE org_id=%s AND project_id=%s", (org_id, project_id))
    candidates = set()
    prefix = f"tenants/{org_id}/projects/{project_id}/"
    for row in cur.fetchall():
        proof = row["provenance"] or {}
        for field, column in (("source", "oss_object"), ("intake", "intake_ref")):
            identity = proof.get(field)
            if not isinstance(identity, dict):
                continue
            key, digest = identity.get("ref"), identity.get("sha256")
            if (isinstance(key, str) and key.startswith(prefix) and key == row[column]
                    and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)):
                candidates.add((key, digest))
    queued = 0
    for key, digest in sorted(candidates):
        # Search all orgs, including tombstones: a foreign reference must never
        # become deletion authority merely because its project is hidden.
        cur.execute("SELECT 1 FROM drawing_versions WHERE project_id<>%s "
                    "AND (oss_object=%s OR intake_ref=%s OR provenance::text LIKE %s) LIMIT 1",
                    (project_id, key, key, "%" + key + "%"))
        if cur.fetchone() is None:
            cur.execute(
                "INSERT INTO project_artifact_sweep (project_id, object_key, object_version_or_sha256) "
                "VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", (project_id, key, digest))
            queued += cur.rowcount
    return queued


def _delete_project_content(cur, org_id, project_id):
    # Explicit allowlist from migrations 0001, 0038, 0073, 0092, 0093, 0096.
    # No table discovery, CASCADE, ledger trigger bypass, shared blob deletion,
    # or deletion of audit-parent rows. Historical drawing identities and jobs
    # may be retained by immutable audit FKs and are not blindly cascaded.
    for table in PROJECT_DELETE_CHILD_TABLES:
        cur.execute(f"DELETE FROM {table} WHERE org_id=%s AND project_id=%s", (org_id, project_id))


def sweep_project_artifacts(project_id, delete_object, *, store=None):
    """Sweep exact queued identities. Failed callbacks remain retryable.

    ``store`` is a transaction runner seam for a fake store in pure tests. A
    row lock serializes concurrent sweepers; no broad key/prefix delete exists.
    """
    def operation(conn):
        with conn.cursor() as cur:
            # Keep the live-row guard, opting in explicitly to lifecycle
            # tombstones: only status='deleted' may authorize a sweep below.
            cur.execute("SELECT status FROM projects WHERE project_id=%s "
                        "AND (deleted_at IS NULL OR status='deleted') FOR UPDATE", (project_id,))
            project = cur.fetchone()
            if project is None or project["status"] != "deleted":
                return 0
            cur.execute("SELECT object_key, object_version_or_sha256 FROM project_artifact_sweep "
                        "WHERE project_id=%s AND swept_at IS NULL ORDER BY object_key FOR UPDATE",
                        (project_id,))
            count = 0
            for row in cur.fetchall():
                key, identity = row["object_key"], row["object_version_or_sha256"]
                try:
                    delete_object(key, identity)
                except Exception:
                    continue
                cur.execute("UPDATE project_artifact_sweep SET swept_at=NOW() WHERE project_id=%s "
                            "AND object_key=%s AND object_version_or_sha256=%s AND swept_at IS NULL",
                            (project_id, key, identity))
                count += 1
            return count
    runner = run_transaction if store is None else store.run_transaction
    # External calls must not be automatically retried with a transaction.
    return runner(operation, isolation="read committed", max_attempts=1)


def delete_project(
    org_id: uuid.UUID, project_id: uuid.UUID, actor_binding_id: uuid.UUID, *,
    idempotency_key: str, confirm_name: Optional[str] = None,
) -> Dict[str, Any]:
    idempotency_key = _validate_idempotency_key(idempotency_key)
    input_digest = _canonical_digest({"project_id": str(project_id), "confirm_name": confirm_name})

    def operation(conn: Any) -> Dict[str, Any]:
        with conn.cursor() as cur:
            project = _project_row(cur, org_id, project_id, include_deleted=True)
            _require_archive_owner(cur, org_id, project_id, actor_binding_id,
                                   include_revoked=project["status"] == "deleted")
            replay = _receipt_replay(
                cur, org_id, project_id, "project_deleted", idempotency_key,
                input_digest,
            )
            if replay is not None:
                return replay
            if project["status"] != "archived" or project["deleted_at"] is not None:
                # PA2 will replace the web DangerZone's old active-project DELETE
                # with Archive, then Delete with a typed name. No legacy bypass.
                raise LifecycleConflict("archive the project before deleting it")
            if not isinstance(confirm_name, str) or confirm_name != project["name"]:
                raise ValueError("confirm_name must exactly match the current project name")
            artifacts_queued = _queue_project_artifacts(cur, org_id, project_id)
            _delete_project_content(cur, org_id, project_id)
            result = {"project_id": str(project_id), "status": "deleted",
                      "artifacts_queued": artifacts_queued,
                      "artifact_inventory": "drawing_publications_only"}
            response = _write_receipt(
                cur, org_id, project_id, actor_binding_id, "project_deleted",
                idempotency_key, input_digest, result,
            )
            cur.execute(
                "UPDATE project_member_bindings SET status = 'revoked', revoked_at = NOW() "
                "WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
                "AND status = 'active'",
                {"org_id": org_id, "project_id": project_id},
            )
            cur.execute(
                "UPDATE projects SET status = 'deleted', deleted_at = NOW(), updated_at = NOW() "
                "WHERE org_id = %(org_id)s AND project_id = %(project_id)s",
                {"org_id": org_id, "project_id": project_id},
            )
            return response

    return run_transaction(operation, isolation="serializable")
