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

Fails closed: when any store purge step fails (a store it cannot inspect or an
exception), no database reference is deleted and ``purge_completed_at`` stays NULL;
the result is ``status='partial'``, ``retryable=True`` and names the failed steps.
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
from .studio_credits import COUNTER_NAMESPACE as CREDIT_COUNTER_NAMESPACE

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
    # Free AI grant claims (0141): identity HMAC and org id only, kept so one
    # identity can never receive a second lifetime grant after offboarding.
    "studio_free_grant_claims",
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
    # {"step", "status": completed | not_applicable | failed | not_started | retained,
    #  "count", "detail"}
    steps: List[Dict[str, Any]] = field(default_factory=list)
    retained_records: List[str] = field(default_factory=lambda: list(RETAINED_RECORDS))
    # partial: a store purge failed, nothing in the DB was deleted; call again
    retryable: bool = False
    failed_steps: List[str] = field(default_factory=list)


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


def _run_hook(refs: List[str], hook: PurgeHook) -> Tuple[int, int, List[str]]:
    """Fire ``hook`` once per ref; an exception is a failure for that ref, never raised.
    -> (purged, nothing-to-purge, distinct error class names)."""
    purged = absent = 0
    errors: List[str] = []
    for ref in refs:
        try:
            outcome = hook(ref)
        except Exception as exc:  # noqa: BLE001 - reported; the DB delete is then skipped
            _LOGGER.warning("offboard purge hook failed: %s", type(exc).__name__)
            errors.append(type(exc).__name__)
            continue
        if outcome is False:
            absent += 1
        else:
            purged += 1
    return purged, absent, _dedup(errors)


def _purge_secrets(refs: List[str], hook: PurgeHook) -> Dict[str, Any]:
    purged, absent, errors = _run_hook(refs, hook)
    notes = []
    if errors:
        notes.append(f"purge_errors={len(refs) - purged - absent} ({','.join(errors)})")
    if absent:
        notes.append(f"not_purged={absent} (external vault purge off or no such secret)")
    return _step("secret_refs_purge", purged, status="failed" if errors else None,
                 detail="; ".join(notes) or None)


def _purge_blobs(refs: List[str], skipped: int, hook: PurgeHook) -> Dict[str, Any]:
    purged, absent, errors = _run_hook(refs, hook)
    notes = []
    unreachable = False
    if hook is default_blob_purge_hook:
        # Cannot see a store, so cannot claim it is empty: unset or missing is a failure.
        roots = (("LEAF_STORE_DIR", _store_root()), ("LEAF_TENANT_GIT_DIR", _git_root()))
        unset = [name for name, root in roots if root is None]
        missing = [name for name, root in roots if root is not None and not root.is_dir()]
        if unset:
            notes.append("not_configured=" + ",".join(unset))
        if missing:
            notes.append("root_not_found=" + ",".join(missing))
        unreachable = bool(unset or missing)
    if errors:
        notes.append(f"purge_errors={len(refs) - purged - absent} ({','.join(errors)})")
    if absent:
        notes.append(f"refs_without_local_object={absent}")
    if skipped:
        notes.append(f"foreign_refs_skipped={skipped}")
    return _step("blob_refs_purge", purged,
                 status="failed" if (errors or unreachable) else None,
                 detail="; ".join(notes) or None)


def _delete_sessions(cur: Any, where: str, params: Dict[str, Any], *,
                     tenant_scoped: bool) -> int:
    """Sessions matching ``where`` (events and requests cascade) plus the rows keyed
    to them without a foreign key. Runs before the project delete, which would
    cascade project sessions away and orphan those rows. A deleted session's
    turn variants no longer carry its project (0157), so they are removed here
    by session rather than by the composite cascade."""
    if not _table_exists(cur, "app_sessions"):
        return 0
    scope = f"session_id IN (SELECT session_id FROM app_sessions WHERE {where})"
    if tenant_scoped:
        scope += " OR tenant_id = %(tenant)s"
    count = 0
    for table in ("app_approvals", "app_session_checkpoints", "app_session_policies",
                  "app_session_turn_variants"):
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


def _update(cur: Any, table: str, assignments: str, where: str, params: Dict[str, Any]) -> int:
    """Update a possibly-absent table. ``table``/``assignments``/``where`` are code literals."""
    if not _table_exists(cur, table):
        return 0
    cur.execute(f"UPDATE {table} SET {assignments} WHERE {where}", params)
    return cur.rowcount


# Sign-in subjects of the org's members that no other org binds actively (an active
# subject is unique across orgs), so a member's access elsewhere is never revoked.
_ORG_SUBJECTS = ("subject IN (SELECT b.external_subject FROM identity_bindings b "
                 "WHERE b.platform_tenant_id = %(org_id)s AND NOT EXISTS ("
                 "SELECT 1 FROM identity_bindings o WHERE o.external_subject = b.external_subject "
                 "AND o.status = 'active' AND o.platform_tenant_id <> b.platform_tenant_id))")


def _delete_identity(cur: Any, params: Dict[str, Any]) -> int:
    params = {"tenant": str(params["org_id"]), **params}
    # Revoke the members' browser sessions and expire their unconsumed logins while
    # the bindings that name them still exist; both are guarded, so a replay counts 0.
    count = _update(cur, "service_browser_sessions", "revoked_at = clock_timestamp()",
                    f"{_ORG_SUBJECTS} AND revoked_at IS NULL", params)
    count += _update(cur, "service_login_challenges", "expires_at = clock_timestamp()",
                     f"{_ORG_SUBJECTS} AND consumed_at IS NULL "
                     "AND expires_at > clock_timestamp()", params)
    # LocalLink devices (0144) are keyed by tenant text, not an orgs foreign key.
    count += _delete(cur, "link_device_nonces", "device_id IN (SELECT device_id "
                     "FROM link_devices WHERE tenant_id = %(tenant)s)", params)
    count += _delete(cur, "link_devices", "tenant_id = %(tenant)s", params)
    # Tenant authority/identity control-plane rows, not project children. Invitations
    # and their receipts reference identity_bindings, so they go first.
    return count + sum(_delete(cur, table, where, params) for table, where in (
        ("org_invitation_receipts", "org_id = %(org_id)s"),
        ("org_invitations", "org_id = %(org_id)s"),
        ("studio_full_access", "org_id = %(org_id)s"),  # Includes discovery events by cascade.
        ("identity_bindings", "platform_tenant_id = %(org_id)s"),
        ("tenant_authority_modes", "org_id = %(org_id)s"),
    ))


def _delete_workspace_credentials(cur: Any, params: Dict[str, Any]) -> int:
    """Org-keyed third-party credentials (0133, 0134, 0140), children first.

    The orgs row is only tombstoned, so their ON DELETE CASCADE never fires.
    Deleting the sealed credential makes it unrecoverable here; provider-side
    OAuth token revocation (server/, needs KMS decrypt) is a follow-up.
    """
    return sum(_delete(cur, table, "org_id = %(org_id)s", params) for table in (
        "workspace_integration_oauth_pending",
        "workspace_integration_results",
        "workspace_integrations",
        "studio_openrouter_keys",
    ))


def _delete_studio_account(cur: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    """Remove the org's Stripe customer and subscription ids with its studio_accounts row.

    studio_usage_invoices cascade from studio_accounts (0127) and are retained as
    financial records, so an account that has invoices keeps a row with both Stripe
    ids NULLed instead of being deleted; no row keeps either id. The kept row is also
    canceled with its checkout reservation (0144) cleared, so nothing can resume it.
    """
    name = "studio_account_delete"
    if not _table_exists(cur, "studio_accounts"):
        return _step(name, 0)
    invoiced = ("EXISTS (SELECT 1 FROM studio_usage_invoices i "
                "WHERE i.org_id = studio_accounts.org_id)")
    cur.execute(
        "UPDATE studio_accounts SET stripe_customer = NULL, stripe_subscription_id = NULL, "
        "checkout_attempt = NULL, checkout_digest = NULL, checkout_expires = NULL, "
        "checkout_session = NULL, checkout_subscription = NULL, checkout_unresolved = 0, "
        f"status = 'canceled', updated_at = now() WHERE org_id = %(org_id)s AND {invoiced} "
        "AND (stripe_customer IS NOT NULL OR stripe_subscription_id IS NOT NULL "
        "OR checkout_attempt IS NOT NULL OR checkout_digest IS NOT NULL "
        "OR checkout_expires IS NOT NULL OR checkout_session IS NOT NULL "
        "OR checkout_subscription IS NOT NULL OR checkout_unresolved <> 0 "
        "OR status <> 'canceled')", params)
    scrubbed = cur.rowcount
    deleted = _delete(cur, "studio_accounts", f"org_id = %(org_id)s AND NOT {invoiced}", params)
    detail = (f"stripe_ids_scrubbed={scrubbed} (row kept as the parent of retained invoices)"
              if scrubbed else None)
    return _step(name, deleted + scrubbed, detail=detail)


# Credit principals (0125): the org itself, its free AI grant principal "trial:<org_id>"
# (0141, studio_free_grants.py) and every guest it claimed. Exact match on
# (principal_kind, principal_id); never a pattern. studio_free_grant_claims rows are NOT
# credit state and are never deleted here: they stop one identity farming a second grant.
_CREDIT_PRINCIPALS = ("((principal_kind = 'org' AND principal_id IN "
                      "(%(principal_org)s, %(principal_trial)s)) OR "
                      "(principal_kind = 'guest' "
                      "AND principal_id = ANY(%(principal_guests)s::text[])))")


def _delete_credit_state(cur: Any, org_id: uuid.UUID) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Delete the credit state of the org and its claimed guests; retain the ledger.

    Runs before the claimed guest rows are deleted. Holds and their cap charges go;
    a daily counter row goes only when no other principal's hold ever charged it
    (the global trial counter is shared by every guest). studio_usage_events and
    studio_usage_invoices are kept as financial records, and a credit account with
    usage events stays as their foreign-key parent (0125 has no cascade). LocalLink
    turn rows (0151) always cost $0 credit, are not financial records, and go.
    -> (credit_state_delete step, billing_records step).
    """
    retained_detail = "usage events and invoices kept as financial records"
    # The org's free AI grant waitlist row (0142) holds its Auth0 subject; it goes.
    # The anti-farming claim (0141) stays.
    waitlist = _delete(cur, "studio_free_grant_waitlist", "org_id = %(org_id)s",
                       {"org_id": org_id})
    if not _table_exists(cur, "studio_credit_accounts"):
        return (_step("credit_state_delete", waitlist),
                _step("billing_records", 0, status="retained", detail=retained_detail))
    guests: List[str] = []
    if _table_exists(cur, "studio_guests"):
        cur.execute("SELECT guest_id FROM studio_guests WHERE claimed_by_org_id = %(org_id)s",
                    {"org_id": org_id})
        guests = [row["guest_id"] for row in cur.fetchall()]
    params = {"org_id": org_id, "principal_org": str(org_id),
              "principal_trial": f"trial:{org_id}", "principal_guests": guests,
              "namespace": CREDIT_COUNTER_NAMESPACE}
    mine = _CREDIT_PRINCIPALS
    charged = ("SELECT c.counter_key FROM studio_credit_hold_caps c "
               "JOIN studio_credit_holds h ON h.hold_id = c.hold_id WHERE ")
    count = waitlist + _delete(cur, "studio_credit_counters",
                    f"namespace = %(namespace)s AND counter_key IN ({charged}{mine} "
                    f"EXCEPT {charged}NOT {mine})", params)
    own_holds = f"hold_id IN (SELECT hold_id FROM studio_credit_holds WHERE {mine})"
    count += _delete(cur, "studio_credit_hold_caps", own_holds, params)
    count += _delete(cur, "studio_credit_holds", mine, params)
    count += _delete(cur, "studio_local_usage_events", f"{mine} AND credit_usd = 0", params)
    count += _delete(cur, "studio_credit_accounts",
                     f"{mine} AND NOT EXISTS (SELECT 1 FROM studio_usage_events e "
                     "WHERE e.principal_kind = studio_credit_accounts.principal_kind "
                     "AND e.principal_id = studio_credit_accounts.principal_id)", params)
    cur.execute(f"SELECT COUNT(*) AS n FROM studio_credit_accounts WHERE {mine}", params)
    kept_accounts = cur.fetchone()["n"]
    cur.execute(f"SELECT COUNT(*) AS n FROM studio_usage_events WHERE {mine}", params)
    retained = cur.fetchone()["n"]
    if _table_exists(cur, "studio_usage_invoices"):
        cur.execute("SELECT COUNT(*) AS n FROM studio_usage_invoices WHERE org_id = %(org_id)s",
                    params)
        retained += cur.fetchone()["n"]
    detail = (f"accounts_kept_as_usage_ledger_parent={kept_accounts}" if kept_accounts
              else None)
    return (_step("credit_state_delete", count, detail=detail),
            _step("billing_records", retained, status="retained", detail=retained_detail))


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
       blob. If either step fails (a hook raised, or an EFS root is unset or missing)
       stop here: nothing in the DB is deleted, ``purge_completed_at`` stays NULL and
       the result is partial and retryable, naming the failed steps.
    4. In one transaction, delete the studio account (its Stripe ids), the credit
       state of the org and its claimed guests (usage events and invoices retained),
       the BYO key, workspace integration and OpenRouter credentials, the claimed
       trial workspaces, sessions, projects (ON DELETE
       CASCADE wipes versions/jobs/built_tools), the drawing store, change sets and
       identity rows, then scrub the org row to a tombstone: status='deleted', name
       NULL, ``purge_completed_at``=NOW() — closes the window.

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
                "WHERE org_id = %(org_id)s RETURNING purge_requested_at",
                {"org_id": org_id},
            )
            requested_at = (cur.fetchone() or {}).get("purge_requested_at")

    # 1. stop billing first; an outage must not block the erasure
    stripe_step = _cancel_subscription(org_id, stripe_cancel_hook)

    # 2. collect refs (reads, org-scoped)
    secret_refs = _dedup(provider(org_id))
    blob_refs, skipped_refs = _collect_blob_refs(org_id)

    # 3. purge out-of-band material — exactly once per ref, before the DB delete
    secret_step = _purge_secrets(secret_refs, key_purge_hook)
    blob_step = _purge_blobs(blob_refs, skipped_refs, blob_purge_hook)

    # fail closed: a store we could not inspect or purge keeps every DB reference
    failed = [step["step"] for step in (secret_step, blob_step) if step["status"] == "failed"]
    if failed:
        blocked = "blocked_by=" + ",".join(failed)

        def _not_started(name: str) -> Dict[str, Any]:
            return _step(name, 0, status="not_started", detail=blocked)

        return OffboardResult(
            org_id=org_id, secret_refs=secret_refs, blob_refs=blob_refs,
            deleted_projects=0, status="partial",
            purge_requested_at=requested_at, purge_completed_at=None,
            retryable=True, failed_steps=failed,
            steps=[stripe_step, _not_started("studio_account_delete"),
                   _not_started("byok_key_delete"),
                   _not_started("workspace_credentials_delete"), secret_step, blob_step]
                  + [_not_started(name) for name in (
                      "projects_delete", "drawing_store_delete",
                      "customization_change_sets_delete", "sessions_delete",
                      "identity_and_authority_delete", "linked_trial_data_delete",
                      "credit_state_delete", "billing_records", "org_tombstone_scrub")],
        )

    # 4. delete the org's data and tombstone the org (single transaction)
    params = {"org_id": org_id, "tenant": str(org_id)}
    with connection() as conn:
        with conn.cursor() as cur:
            account_step = _delete_studio_account(cur, params)
            # before _delete_linked_trial removes the claimed guest rows it keys on
            credit_step, billing_step = _delete_credit_state(cur, org_id)
            byok = _delete(cur, "studio_byok_keys", "org_id = %(org_id)s", params)
            workspace_credentials = _delete_workspace_credentials(cur, params)
            trial = _delete_linked_trial(cur, org_id)
            # A deleted conversation (0157) left the tenant and project keys and
            # keeps its owner in deleted_tenant_id / deleted_org_id.
            sessions = _delete_sessions(
                cur, "tenant_id = %(tenant)s OR org_id = %(org_id)s"
                " OR deleted_tenant_id = %(tenant)s OR deleted_org_id = %(org_id)s", params,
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
            account_step,
            _step("byok_key_delete", byok),
            _step("workspace_credentials_delete", workspace_credentials),
            secret_step,
            blob_step,
            _step("projects_delete", deleted_projects),
            _step("drawing_store_delete", drawings),
            _step("customization_change_sets_delete", change_sets),
            _step("sessions_delete", sessions),
            _step("identity_and_authority_delete", identity),
            _step("linked_trial_data_delete", trial),
            credit_step,
            billing_step,
            _step("org_tombstone_scrub", 1),
        ],
    )
