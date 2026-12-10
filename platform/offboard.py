"""Tenant offboarding / deletion cascade — the day-one compliance exception.

The fleet-wide rule is "never hard-delete." This entity is the explicit, authorized
exception: a B2B PE-stamp buyer will demand deletion-on-request. This module is the
ONLY hard-delete path — there is deliberately no general-purpose delete anywhere else.

``offboard_org`` cancels the org's Stripe subscription (best effort), purges
out-of-band material the DB cascade cannot reach (vault secrets, the EFS drawing
store, the tenant git repo) via hooks, then deletes the org's data in one transaction
and scrubs the ``orgs`` row to a tombstone (status='deleted', name NULL) so an audit
line survives without retaining tenant IP. ``OffboardResult.steps`` reports what each
step actually did; nothing is listed as completed that did not happen.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from . import studio_stripe
from .db import connection

_LOGGER = logging.getLogger(__name__)

# ref-shaped hooks injected by the caller. A hook that returns False did nothing for
# that ref (no local object, external vault purge off); any other return is a purge.
PurgeHook = Callable[[str], Optional[bool]]
SecretRefProvider = Callable[[uuid.UUID], Iterable[str]]
StripeCancelHook = Callable[[uuid.UUID], Dict[str, Any]]

CREDENTIAL_PURGE_ENV = "LEAF_PLATFORM_CREDENTIAL_PURGE_ENABLED"
CREDENTIAL_RECOVERY_DAYS = 7

# Disclosed as kept after offboarding (privacy.md sections 5 and 6).
RETAINED_RECORDS = (
    "orgs_tombstone_id_and_dates",
    "billing_usage_ledger",
    "stripe_invoice_references",
    "terms_acceptance_records",
    "encrypted_db_backups_35d",
    "encrypted_efs_backups_104d",
)

_CREDENTIAL_REF = re.compile(r"leaf/[0-9a-f-]{36}/credentials")


class OrgNotFound(Exception):
    """Raised when offboard targets an org_id that does not exist."""


@dataclass
class OffboardResult:
    org_id: uuid.UUID
    secret_refs: List[str] = field(default_factory=list)
    blob_refs: List[str] = field(default_factory=list)
    deleted_projects: int = 0
    status: str = "deleted"
    # hard-PURGE audit window (migration 0002; DELETION-OFFBOARDING-DESIGN.md sec 3 step 2)
    purge_requested_at: Optional[datetime] = None
    purge_completed_at: Optional[datetime] = None
    # {"step", "status": completed | not_applicable | failed, "count", "detail"}
    steps: List[Dict[str, Any]] = field(default_factory=list)
    retained_records: List[str] = field(default_factory=lambda: list(RETAINED_RECORDS))


def _default_secret_ref_provider(org_id: uuid.UUID) -> List[str]:
    """v1 fallback: the org's canonical credential ref.

    The credential-broker sibling (the keystone) owns real secret storage; at
    integration it supplies the true provider. Ref shape mirrors the vault prior art
    (a fixed namespace prefix, then <deployment_id>/<key>); here deployment == org.
    """
    return [f"leaf/{org_id}/credentials"]


def _dedup(refs: Iterable[Optional[str]]) -> List[str]:
    """Distinct, order-preserving, non-null — guarantees exactly-once hook firing."""
    return list(dict.fromkeys(r for r in refs if r))


def _step(name: str, count: int, *, status: Optional[str] = None,
          detail: Optional[str] = None) -> Dict[str, Any]:
    """One receipt; nothing found to delete reads as not_applicable, not completed."""
    return {"step": name, "status": status or ("completed" if count else "not_applicable"),
            "count": count, "detail": detail}


# --------------------------------------------------------------------------- #
# EFS paths (strict containment; a ref is tenant-influenced data)
# --------------------------------------------------------------------------- #
def _store_root() -> Optional[Path]:
    value = os.environ.get("LEAF_STORE_DIR", "").strip()
    return Path(value) if value else None


def _git_root() -> Optional[Path]:
    value = (os.environ.get("LEAF_TENANT_GIT_DIR", "").strip()
             or os.environ.get("LEAF_TENANT_BARE_BASE", "").strip())
    return Path(value) if value else None


def _contained(root: Path, *parts: str) -> Path:
    """``root/parts`` with no link at or below root; ValueError on any escape."""
    base = root.resolve()
    candidate = base.joinpath(*parts)
    if candidate == base or os.path.islink(candidate) or candidate.resolve() != candidate:
        raise ValueError("blob ref does not resolve inside its store root")
    candidate.relative_to(base)
    return candidate


def _relative_parts(ref: str) -> List[str]:
    if (not ref or "\x00" in ref or ref[0] in "/\\"
            or re.match(r"[A-Za-z]:[\\/]", ref)):
        raise ValueError("blob ref is not a relative object key")
    parts = [part for part in re.split(r"[\\/]", ref) if part not in ("", ".")]
    if not parts or ".." in parts:
        raise ValueError("blob ref escapes its store root")
    return parts


def _efs_target(ref: str) -> Optional[Path]:
    """The tenant directory an ``efs:`` sentinel names, or None if its root is unset."""
    kind, _, raw = ref.partition("/")
    tenant = str(uuid.UUID(raw))
    if tenant != raw:
        raise ValueError("efs ref does not name a canonical tenant id")
    if kind == "efs:drawings":
        root, parts = _store_root(), ("tenants", tenant)
    elif kind == "efs:tenant-git":
        root, parts = _git_root(), (f"{tenant}.git",)
    else:
        raise ValueError("unknown efs ref kind")
    return None if root is None else _contained(root, *parts)


def default_blob_purge_hook(ref: str) -> bool:
    """Delete one ref's bytes from EFS. True if something was removed, False when
    nothing is stored there (idempotent); ValueError when the ref escapes its root."""
    if ref.startswith("efs:"):
        target = _efs_target(ref)
        if target is None or not os.path.isdir(target):
            return False
        shutil.rmtree(target)
        return True
    parts = _relative_parts(ref)
    removed = False
    for root in (_store_root(), _git_root()):
        if root is None:
            continue
        candidate = _contained(root, *parts)
        if os.path.isfile(candidate):
            os.remove(candidate)
            removed = True
    return removed


def default_key_purge_hook(ref: str) -> bool:
    """Purge one secret ref. ``studio_byok:<org_id>`` deletes the stored BYO key;
    ``leaf/<org_id>/credentials`` schedules the Secrets Manager secret's deletion,
    only when LEAF_PLATFORM_CREDENTIAL_PURGE_ENABLED=1. False: nothing was purged."""
    if ref.startswith("studio_byok:"):
        org_id = uuid.UUID(ref.partition(":")[2])
        with connection() as conn:
            with conn.cursor() as cur:
                return _delete(cur, "studio_byok_keys", "org_id = %(org_id)s",
                               {"org_id": org_id}) > 0
    if (os.environ.get(CREDENTIAL_PURGE_ENV, "0").strip() != "1"
            or not _CREDENTIAL_REF.fullmatch(ref)):
        return False
    client = studio_stripe._secrets_client_factory()
    try:
        if client.describe_secret(SecretId=ref).get("DeletedDate") is None:
            client.delete_secret(SecretId=ref, RecoveryWindowInDays=CREDENTIAL_RECOVERY_DAYS)
    except Exception as exc:
        response = getattr(exc, "response", None) or {}
        if response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            return False
        raise
    return True


def default_stripe_cancel_hook(org_id: uuid.UUID) -> Dict[str, Any]:
    with connection() as conn:
        return studio_stripe.cancel_subscription_for_offboard(conn, org_id)


# --------------------------------------------------------------------------- #
# Database helpers
# --------------------------------------------------------------------------- #
def _table_exists(cur: Any, table: str) -> bool:
    cur.execute("SELECT to_regclass(%(table)s::text) IS NOT NULL AS present", {"table": table})
    return bool(cur.fetchone()["present"])


def _delete(cur: Any, table: str, where: str, params: Dict[str, Any]) -> int:
    """Delete from a possibly-absent table. ``table``/``where`` are code literals."""
    if not _table_exists(cur, table):
        return 0
    cur.execute(f"DELETE FROM {table} WHERE {where}", params)
    return cur.rowcount


def _linked_trial(cur: Any, org_id: uuid.UUID) -> Dict[str, List[Any]]:
    """The guests this org claimed, with the one project and session each was bound to."""
    linked: Dict[str, List[Any]] = {"guests": [], "projects": [], "sessions": []}
    if not _table_exists(cur, "studio_guests"):
        return linked
    cur.execute(
        "SELECT g.guest_id, p.project_id, p.session_id FROM studio_guests g "
        "LEFT JOIN studio_guest_projects p ON p.guest_id = g.guest_id "
        "WHERE g.claimed_by_org_id = %(org_id)s",
        {"org_id": org_id},
    )
    for row in cur.fetchall():
        linked["guests"].append(row["guest_id"])
        if row["project_id"] is not None:
            linked["projects"].append(row["project_id"])
            linked["sessions"].append(row["session_id"])
    return linked


def _owned_ref(ref: str, org_id: uuid.UUID, trial_projects: Iterable[uuid.UUID]) -> bool:
    """False for a stored ref that names another tenant's bytes.

    ``built_tools.source_ref`` is caller-supplied and trial refs live under the shared
    Trial Service Org, so neither may steer the purge into a foreign tenant's
    directory or an ``efs:`` sentinel (those are only ever generated here).
    """
    if ref.startswith("efs:"):
        return False
    parts = [part.lower() for part in re.split(r"[\\/]", ref) if part not in ("", ".")]
    if not parts or ".." in parts:
        return True  # let the hook refuse it loudly
    own = str(org_id)
    if parts[0] == "tenants":
        if len(parts) > 1 and parts[1] == own:
            return True
        return (len(parts) > 3 and parts[2] == "projects"
                and parts[3] in {str(project) for project in trial_projects})
    if parts[0].endswith(".git"):
        return parts[0] == f"{own}.git"
    return True


def _collect_blob_refs(org_id: uuid.UUID) -> Tuple[List[str], int]:
    """-> (refs to purge, count of stored refs skipped as another tenant's)."""
    params: Dict[str, Any] = {"org_id": org_id, "tenant": str(org_id)}
    with connection() as conn:
        with conn.cursor() as cur:
            trial = _linked_trial(cur, org_id)
            params["trial_projects"] = trial["projects"]
            scopes = ["org_id = %(org_id)s"]
            if trial["projects"]:
                scopes.append("project_id = ANY(%(trial_projects)s::uuid[])")
            selects = []
            for scope in scopes:
                selects += [
                    f"SELECT oss_object AS ref FROM drawing_versions WHERE {scope}",
                    f"SELECT intake_ref AS ref FROM drawing_versions WHERE {scope}",
                    f"SELECT source_ref AS ref FROM built_tools WHERE {scope}",
                ]
            if _table_exists(cur, "drawing_store_versions"):
                selects.append("SELECT object_key AS ref FROM drawing_store_versions "
                               "WHERE tenant_id = %(tenant)s")
            cur.execute(" UNION ALL ".join(selects), params)
            stored = _dedup(row["ref"] for row in cur.fetchall())
    owned = [ref for ref in stored if _owned_ref(ref, org_id, trial["projects"])]
    # The tenant's own EFS directories, when present. Never the Trial Service Org's:
    # that tenant directory is shared by every guest.
    for sentinel in (f"efs:drawings/{org_id}", f"efs:tenant-git/{org_id}"):
        target = _efs_target(sentinel)
        if target is not None and os.path.lexists(target):
            owned.append(sentinel)
    return owned, len(stored) - sum(1 for ref in owned if not ref.startswith("efs:"))


def collect_blob_refs(org_id: uuid.UUID) -> List[str]:
    """Out-of-band blob refs owned by the org or by a trial project it claimed."""
    return _collect_blob_refs(org_id)[0]


# --------------------------------------------------------------------------- #
# Purge steps
# --------------------------------------------------------------------------- #
def _cancel_subscription(org_id: uuid.UUID, hook: Optional[StripeCancelHook]) -> Dict[str, Any]:
    name = "stripe_subscription_cancel"
    if hook is not None:
        try:
            return dict(hook(org_id))
        except Exception as exc:  # noqa: BLE001 - never blocks the erasure
            _LOGGER.warning("offboard stripe cancel failed: %s", type(exc).__name__)
            return _step(name, 0, status="failed",
                         detail=f"stripe_cancel_failed:{type(exc).__name__}")
    with connection() as conn:
        with conn.cursor() as cur:
            live = False
            if _table_exists(cur, "studio_accounts"):
                cur.execute(
                    "SELECT 1 AS live FROM studio_accounts WHERE org_id = %(org_id)s "
                    "AND stripe_subscription_id IS NOT NULL AND status <> 'canceled'",
                    {"org_id": org_id},
                )
                live = cur.fetchone() is not None
    if live:
        return _step(name, 0, status="failed", detail="stripe_cancel_hook_not_configured")
    return _step(name, 0, detail="no active subscription")


def _purge_secrets(refs: List[str], hook: PurgeHook) -> Dict[str, Any]:
    purged = sum(1 for ref in refs if hook(ref) is not False)
    detail = None
    if purged < len(refs):
        detail = f"not_purged={len(refs) - purged} (external vault purge off or no such secret)"
    return _step("secret_refs_purge", purged, detail=detail)


def _purge_blobs(refs: List[str], skipped: int, hook: PurgeHook) -> Dict[str, Any]:
    purged = sum(1 for ref in refs if hook(ref) is not False)
    status, notes = None, []
    if hook is default_blob_purge_hook:
        unset = [name for name, root in (("LEAF_STORE_DIR", _store_root()),
                                         ("LEAF_TENANT_GIT_DIR", _git_root())) if root is None]
        if unset:
            # Cannot see the store, so cannot claim it is empty.
            status = "failed"
            notes.append("not_configured=" + ",".join(unset))
    if purged < len(refs):
        notes.append(f"refs_without_local_object={len(refs) - purged}")
    if skipped:
        notes.append(f"foreign_refs_skipped={skipped}")
    return _step("blob_refs_purge", purged, status=status, detail="; ".join(notes) or None)


def _delete_sessions(cur: Any, where: str, params: Dict[str, Any], *,
                     tenant_scoped: bool) -> int:
    """Sessions matching ``where`` (events and requests cascade) plus the rows keyed
    to them without a foreign key. Runs before the project delete, which would
    cascade project sessions away and orphan those rows."""
    if not _table_exists(cur, "app_sessions"):
        return 0
    scope = f"session_id IN (SELECT session_id FROM app_sessions WHERE {where})"
    if tenant_scoped:
        scope += " OR tenant_id = %(tenant)s"
    count = 0
    for table in ("app_approvals", "app_session_checkpoints", "app_session_policies"):
        count += _delete(cur, table, scope, params)
    return count + _delete(cur, "app_sessions", where, params)


def _delete_projects(cur: Any, where: str, params: Dict[str, Any]) -> int:
    # project_artifact_sweep's project FK does not cascade (0113).
    _delete(cur, "project_artifact_sweep",
            f"project_id IN (SELECT project_id FROM projects WHERE {where})", params)
    cur.execute(f"DELETE FROM projects WHERE {where}", params)
    return cur.rowcount


def _delete_linked_trial(cur: Any, org_id: uuid.UUID) -> int:
    """Erase the trial workspaces this org claimed. Scoped to those guests' ids: the
    Trial Service Org and every other guest's rows stay as they are."""
    trial = _linked_trial(cur, org_id)
    if not trial["guests"]:
        return 0
    params = {**trial, "org_id": org_id}
    count = _delete_sessions(cur, "session_id = ANY(%(sessions)s::text[])", params,
                             tenant_scoped=False)
    count += _delete(cur, "studio_guest_projects", "guest_id = ANY(%(guests)s::text[])", params)
    if trial["projects"]:
        # The immutable-ledger triggers (0003) admit a cascade only while the owning
        # org is 'offboarding'. Mark the trial org so for these deletes alone; the
        # status is restored below in this same transaction, so no reader sees it.
        cur.execute(
            "SELECT org_id, status FROM orgs WHERE org_id <> %(org_id)s AND org_id IN "
            "(SELECT org_id FROM projects WHERE project_id = ANY(%(projects)s::uuid[])) "
            "ORDER BY org_id FOR NO KEY UPDATE", params)
        owners = cur.fetchall()
        for owner in owners:
            cur.execute("UPDATE orgs SET status = 'offboarding' WHERE org_id = %(owner)s",
                        {"owner": owner["org_id"]})
        count += _delete_projects(cur, "project_id = ANY(%(projects)s::uuid[])", params)
        for owner in owners:
            cur.execute("UPDATE orgs SET status = %(status)s WHERE org_id = %(owner)s",
                        {"owner": owner["org_id"], "status": owner["status"]})
    return count + _delete(cur, "studio_guests", "guest_id = ANY(%(guests)s::text[])", params)


def _delete_drawing_store(cur: Any, params: Dict[str, Any]) -> int:
    # drawing_store_versions cascade from their manifest (0016).
    return sum(_delete(cur, table, "tenant_id = %(tenant)s", params)
               for table in ("drawing_upload_attempts", "drawing_store_manifests"))


def _delete_customization(cur: Any, params: Dict[str, Any]) -> int:
    """Change sets and everything that references them, children first."""
    by_tenant = "tenant_id = %(tenant)s"
    by_change_set = ("change_set_id IN (SELECT change_set_id FROM customization_change_sets "
                     "WHERE tenant_id = %(tenant)s)")
    return sum(_delete(cur, table, where, params) for table, where in (
        ("effective_catalogs", by_tenant),
        ("customization_publication_requests", by_tenant),
        ("customization_removal_requests", by_tenant),
        ("customization_stage_attempt_history", by_change_set),
        ("customization_stage_grants", by_change_set),
        ("customization_review_decisions", by_tenant),
        ("customization_audit_events", by_tenant),
        ("customization_confirmations", by_tenant),
        ("customization_change_sets", by_tenant),
    ))


def _delete_identity(cur: Any, params: Dict[str, Any]) -> int:
    # Tenant authority/identity control-plane rows, not project children. Invitations
    # and their receipts reference identity_bindings, so they go first.
    return sum(_delete(cur, table, where, params) for table, where in (
        ("org_invitation_receipts", "org_id = %(org_id)s"),
        ("org_invitations", "org_id = %(org_id)s"),
        ("identity_bindings", "platform_tenant_id = %(org_id)s"),
        ("tenant_authority_modes", "org_id = %(org_id)s"),
    ))


def offboard_org(org_id: uuid.UUID, *,
                 key_purge_hook: PurgeHook,
                 blob_purge_hook: PurgeHook,
                 secret_ref_provider: Optional[SecretRefProvider] = None,
                 stripe_cancel_hook: Optional[StripeCancelHook] = None) -> OffboardResult:
    """Delete everything owned by ``org_id`` and purge its out-of-band material.

    0. Stamp ``purge_requested_at`` (COALESCE first-wins) — opens the auditable
       erasure window (design sec 3 step 2) — and mark the org 'offboarding'.
    1. Cancel the Stripe subscription (best effort; a failure is reported, not raised).
    2. Collect secret refs (via provider) and blob refs (from the DB), org-scoped.
    3. Fire ``key_purge_hook`` once per secret ref and ``blob_purge_hook`` once per
       blob. A hook that raises stops here, before the rows naming the blobs are gone,
       so the call can be retried.
    4. In one transaction, delete the BYO key, the claimed trial workspaces, sessions,
       projects (ON DELETE CASCADE wipes versions/jobs/built_tools), the drawing store,
       change sets and identity rows, then scrub the org row to a tombstone:
       status='deleted', name NULL, ``purge_completed_at``=NOW() — closes the window.

    Never touches any other org's rows. Idempotency: a second call on a tombstoned
    org keeps the original ``purge_requested_at`` (COALESCE), purges an empty ref
    set, and deletes zero projects.
    """
    provider = secret_ref_provider or _default_secret_ref_provider

    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT org_id FROM orgs WHERE org_id = %(org_id)s", {"org_id": org_id}
            )
            if cur.fetchone() is None:
                raise OrgNotFound(str(org_id))
            # step 0/2: record erasure intent (first-request-wins) + in-progress status
            cur.execute(
                "UPDATE orgs SET status = 'offboarding', "
                "purge_requested_at = COALESCE(purge_requested_at, NOW()) "
                "WHERE org_id = %(org_id)s",
                {"org_id": org_id},
            )

    # 1. stop billing first; an outage must not block the erasure
    stripe_step = _cancel_subscription(org_id, stripe_cancel_hook)

    # 2. collect refs (reads, org-scoped)
    secret_refs = _dedup(provider(org_id))
    blob_refs, skipped_refs = _collect_blob_refs(org_id)

    # 3. purge out-of-band material — exactly once per ref, before the DB delete
    secret_step = _purge_secrets(secret_refs, key_purge_hook)
    blob_step = _purge_blobs(blob_refs, skipped_refs, blob_purge_hook)

    # 4. delete the org's data and tombstone the org (single transaction)
    params = {"org_id": org_id, "tenant": str(org_id)}
    with connection() as conn:
        with conn.cursor() as cur:
            byok = _delete(cur, "studio_byok_keys", "org_id = %(org_id)s", params)
            trial = _delete_linked_trial(cur, org_id)
            sessions = _delete_sessions(
                cur, "tenant_id = %(tenant)s OR org_id = %(org_id)s", params,
                tenant_scoped=True)
            deleted_projects = _delete_projects(cur, "org_id = %(org_id)s", params)
            drawings = _delete_drawing_store(cur, params)
            change_sets = _delete_customization(cur, params)
            identity = _delete_identity(cur, params)
            # tombstone + close the erasure window (purge_completed_at=NOW())
            cur.execute(
                "UPDATE orgs SET name = NULL, tier = 'deleted', status = 'deleted', "
                "deleted_at = COALESCE(deleted_at, NOW()), "
                "offboarded_at = COALESCE(offboarded_at, NOW()), "
                "purge_completed_at = NOW() WHERE org_id = %(org_id)s "
                "RETURNING purge_requested_at, purge_completed_at",
                params,
            )
            stamps = cur.fetchone() or {}

    return OffboardResult(
        org_id=org_id, secret_refs=secret_refs, blob_refs=blob_refs,
        deleted_projects=deleted_projects, status="deleted",
        purge_requested_at=stamps.get("purge_requested_at"),
        purge_completed_at=stamps.get("purge_completed_at"),
        steps=[
            stripe_step,
            _step("byok_key_delete", byok),
            secret_step,
            blob_step,
            _step("projects_delete", deleted_projects),
            _step("drawing_store_delete", drawings),
            _step("customization_change_sets_delete", change_sets),
            _step("sessions_delete", sessions),
            _step("identity_and_authority_delete", identity),
            _step("linked_trial_data_delete", trial),
            _step("org_tombstone_scrub", 1),
        ],
    )
