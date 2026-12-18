"""Org-scoped persistence for the canonical Project/Job entity.

THE tenant-isolation boundary (v1, application-layer): every read function takes
``org_id`` as its required first argument and binds ``WHERE org_id = %(org_id)s``.
A read for a resource not owned by the caller's org returns ``None`` / ``[]`` — the
API turns a missing single resource into HTTP 404 (never 403: a 403 leaks existence).

``tests/test_store_guard.py`` statically asserts that every SELECT in this module
carries an org_id predicate and that every read function's first parameter is
``org_id`` — so a future read cannot silently skip org scoping.

Ports the orchestration platform's tenancy store (loadDeployments/findDeployment/
saveDeployment) to org-scoped list/get/create.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from psycopg.types.json import Jsonb
from psycopg.errors import UniqueViolation

from .db import connection, cursor, run_transaction
from .models import (
    BuiltTool,
    CanonicalHash,
    DrawingArtifact,
    DrawingVersion,
    HistoryOperation,
    IdentityBinding,
    Job,
    Org,
    Project,
    SolveRecord,
    AUTHORITY_MODES,
    canonical_hash,
    verify_canonical_hash,
    new_uuid,
)

OrgId = uuid.UUID
ProjectId = uuid.UUID

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ACCOUNT_UPLOAD_ID_RE = re.compile(r"^u-[0-9a-f]{10}$")


def is_account_upload_source_id(value: object) -> bool:
    """Accept only current canonical UUID receipts or the legacy upload form."""
    if not isinstance(value, str):
        return False
    if _ACCOUNT_UPLOAD_ID_RE.fullmatch(value) is not None:
        return True
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


class DrawingImportUnavailable(ValueError):
    """The project or source cannot be disclosed to this caller."""


class DrawingImportForbidden(ValueError):
    """The verified platform actor cannot mutate this project."""


class DrawingImportConflict(ValueError):
    """An idempotency key or immutable source version conflicts."""


class IdentityBindingPairConflict(ValueError):
    """The requested pair conflicts with durable tenant or identity state."""


class IdentityBindingPairPrincipalDrift(ValueError):
    """The verified operator principal changed before the transaction locked it."""


class ProjectRepositoryAuthorityConflict(ValueError):
    """A project mapping conflicts with the immutable server-owned authority."""


class ProjectUnavailable(ValueError):
    """A named project cannot be written, with ``reason`` saying exactly why.

    Subclasses ValueError so every existing ``except ValueError`` keeps working;
    ``reason`` is the machine-readable discriminator ("soft_deleted",
    "not_found", "state_changed") for callers that want to branch instead of
    reading prose.
    """

    def __init__(self, message: str, *, reason: str, project_id: object,
                 deleted_at: Optional[datetime] = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.project_id = str(project_id)
        self.deleted_at = deleted_at


class ProjectSoftDeleted(ProjectUnavailable):
    """The project exists in this org but has been soft-deleted.

    Recovery, deliberately NOT in the message text (an error body that a tenant
    may see should not carry a runnable statement or schema detail):
    ``UPDATE projects SET deleted_at = NULL, status = 'active'
    WHERE org_id = ... AND project_id = ...``.
    """


class ProjectNotFound(ProjectUnavailable):
    """No project with that id is visible to this org."""


def _project_absence(cur: Any, org_id: uuid.UUID,
                     project_id: uuid.UUID) -> ProjectUnavailable:
    """Explain WHY a live-project match returned nothing. Failure path only.

    A guarded INSERT ... SELECT FROM live_projects that matches nothing conflates
    three different situations, and the generic "project not found" it used to
    raise sent a release lane 40 minutes down the wrong diagnosis on 2026-08-28
    (a soft-deleted project read as a permission fault, then as an app bug).
    This runs ONE extra query, only after the write has already failed, so the
    hot path pays nothing for it.

    Deliberately scoped to the caller's own org: probing whether some OTHER
    tenant owns the id would turn this message into a cross-tenant existence
    oracle, which is exactly what this module's "404, never 403" rule exists to
    prevent. "no such project" and "owned by another org" therefore stay ONE
    case on purpose -- distinguishing them in the message is a privacy defect,
    not a diagnostic improvement.
    """
    cur.execute(
        "SELECT status, deleted_at FROM projects "
        "WHERE org_id = %(org_id)s AND project_id = %(project_id)s",
        {"org_id": org_id, "project_id": project_id},
    )
    row = cur.fetchone()
    if row is None:
        return ProjectNotFound(
            f"project {project_id} not found in org {org_id}",
            reason="not_found", project_id=project_id,
        )
    deleted_at, status = row["deleted_at"], row["status"]
    if deleted_at is None and status != "deleted":
        # The guarded read and this one disagree, so liveness flipped under a
        # concurrent writer. Say that instead of inventing a cause.
        return ProjectUnavailable(
            f"project {project_id} liveness changed concurrently "
            f"(status={status!r}); retry the operation",
            reason="state_changed", project_id=project_id,
        )
    stamp = deleted_at.isoformat() if deleted_at is not None else None
    return ProjectSoftDeleted(
        f"project {project_id} is soft-deleted (deleted_at={stamp}, "
        f"status={status!r}) and cannot be written",
        reason="soft_deleted", project_id=project_id, deleted_at=deleted_at,
    )


def _canonical_authority_uuid(value: object, field: str) -> uuid.UUID:
    if not isinstance(value, (str, uuid.UUID)):
        raise ValueError(f"{field} must be a canonical UUID")
    raw = str(value)
    try:
        parsed = uuid.UUID(raw)
    except ValueError as exc:
        raise ValueError(f"{field} must be a canonical UUID") from exc
    if str(parsed) != raw:
        raise ValueError(f"{field} must be a canonical UUID")
    return parsed


def register_project_repository_authority(
    tenant_id: object, organization_id: object, project_id: object, repo_key: object,
) -> Dict[str, str]:
    """Create or replay one immutable server-owned project repository mapping."""
    tenant = _canonical_authority_uuid(tenant_id, "tenant_id")
    organization = _canonical_authority_uuid(organization_id, "organization_id")
    project = _canonical_authority_uuid(project_id, "project_id")
    repository = _canonical_authority_uuid(repo_key, "repo_key")
    if tenant != organization:
        raise ProjectRepositoryAuthorityConflict("project repository authority is unavailable")
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            # status='active' alone missed a project soft-deleted by
            # store.soft_delete_project, which leaves status untouched.
            "SELECT project_id FROM live_projects WHERE org_id = %(organization)s "
            "AND project_id = %(project)s AND status = 'active' FOR UPDATE",
            {"organization": organization, "project": project},
        )
        if cur.fetchone() is None:
            raise ProjectRepositoryAuthorityConflict("project repository authority is unavailable")
        cur.execute(
            "INSERT INTO project_repository_authorities "
            "(tenant_id, organization_id, project_id, repo_key) VALUES "
            "(%(tenant)s, %(organization)s, %(project)s, %(repo)s) "
            "ON CONFLICT (tenant_id, organization_id, project_id) DO NOTHING",
            {"tenant": tenant, "organization": organization, "project": project,
             "repo": repository},
        )
        cur.execute(
            "SELECT tenant_id, organization_id, project_id, repo_key "
            "FROM project_repository_authorities WHERE tenant_id = %(tenant)s "
            "AND organization_id = %(organization)s AND project_id = %(project)s FOR UPDATE",
            {"tenant": tenant, "organization": organization, "project": project},
        )
        row = cur.fetchone()
        if row is None or row["repo_key"] != repository:
            raise ProjectRepositoryAuthorityConflict("project repository authority conflicts")
    return {key: str(row[key]) for key in
            ("tenant_id", "organization_id", "project_id", "repo_key")}


def ensure_project_repository_authority(
    tenant_id: object, organization_id: object, project_id: object,
) -> Dict[str, str]:
    """Mint once under the live project lock; concurrent admissions converge."""
    tenant = _canonical_authority_uuid(tenant_id, "tenant_id")
    organization = _canonical_authority_uuid(organization_id, "organization_id")
    project = _canonical_authority_uuid(project_id, "project_id")
    if tenant != organization:
        raise ProjectRepositoryAuthorityConflict("project repository authority is unavailable")
    params = {"tenant": tenant, "organization": organization, "project": project,
              "repo": uuid.uuid4()}
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT project_id FROM live_projects WHERE org_id = %(organization)s "
            "AND project_id = %(project)s AND status = 'active' FOR UPDATE", params)
        if cur.fetchone() is None:
            raise ProjectRepositoryAuthorityConflict("project repository authority is unavailable")
        cur.execute(
            "INSERT INTO project_repository_authorities "
            "(tenant_id, organization_id, project_id, repo_key) VALUES "
            "(%(tenant)s, %(organization)s, %(project)s, %(repo)s) "
            "ON CONFLICT (tenant_id, organization_id, project_id) DO NOTHING", params)
        cur.execute(
            "SELECT tenant_id, organization_id, project_id, repo_key "
            "FROM project_repository_authorities WHERE tenant_id = %(tenant)s "
            "AND organization_id = %(organization)s AND project_id = %(project)s FOR UPDATE", params)
        row = cur.fetchone()
        if row is None:
            raise ProjectRepositoryAuthorityConflict("project repository authority is unavailable")
    return {key: str(row[key]) for key in
            ("tenant_id", "organization_id", "project_id", "repo_key")}


def resolve_project_repository_authority(
    tenant_id: object, organization_id: object, project_id: object,
) -> Optional[Dict[str, str]]:
    """Resolve by the complete authority tuple without accepting repository hints."""
    tenant = _canonical_authority_uuid(tenant_id, "tenant_id")
    organization = _canonical_authority_uuid(organization_id, "organization_id")
    project = _canonical_authority_uuid(project_id, "project_id")
    if tenant != organization:
        return None
    with cursor() as cur:
        cur.execute(
            "SELECT tenant_id, organization_id, project_id, repo_key "
            "FROM project_repository_authorities WHERE tenant_id = %(tenant)s "
            "AND organization_id = %(organization)s AND project_id = %(project)s",
            {"tenant": tenant, "organization": organization, "project": project},
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {key: str(row[key]) for key in
            ("tenant_id", "organization_id", "project_id", "repo_key")}

# --------------------------------------------------------------------------- #
# writes
# --------------------------------------------------------------------------- #

def create_org(name: str, tier: str = "hosted_starter",
               org_id: Optional[uuid.UUID] = None, *, account_class: str = "customer") -> Org:
    if account_class not in ("customer", "production_acceptance"):
        raise ValueError("invalid organization account class")
    oid = org_id or new_uuid()
    with cursor() as cur:
        cur.execute(
            "INSERT INTO orgs (org_id, name, tier, account_class) "
            "VALUES (%(org_id)s, %(name)s, %(tier)s, %(account_class)s) "
            "RETURNING org_id, name, tier, account_class, status, created_at, offboarded_at, "
            "deleted_at, purge_requested_at, purge_completed_at",
            {"org_id": oid, "name": name, "tier": tier, "account_class": account_class},
        )
        return Org.from_row(cur.fetchone())


def set_org_tier(org_id: uuid.UUID, tier: str) -> Optional[Org]:
    """Billing-driven stored-tier update (contract/BILLING.md §3).

    Guarded to ACTIVE rows in the same statement (TOCTOU: an org offboarded
    between the caller's read and this write is left untouched — offboarding
    state must never be resurrected into a billable tier). Returns the updated
    row, or ``None`` when no active row matched.
    """
    with cursor() as cur:
        cur.execute(
            "UPDATE orgs SET tier = %(tier)s "
            "WHERE org_id = %(org_id)s AND status = 'active' AND account_class = 'customer' "
            "RETURNING org_id, name, tier, account_class, status, created_at, offboarded_at",
            {"org_id": org_id, "tier": tier},
        )
        row = cur.fetchone()
        return Org.from_row(row) if row else None


def create_org_with_identity(name: str, external_authority: str, external_subject: str, *,
                             tier: str = "hosted_starter") -> Org:
    """Atomically bootstrap an org and its first verified identity binding.

    A concurrent request for the same external subject rolls the org insert back
    instead of leaving an unreachable tenant row behind.
    """
    org_id, binding_id, user_id = new_uuid(), new_uuid(), new_uuid()
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO orgs (org_id, name, tier) VALUES (%(org_id)s, %(name)s, %(tier)s) "
                    "RETURNING org_id, name, tier, account_class, status, created_at, offboarded_at, "
                    "deleted_at, purge_requested_at, purge_completed_at",
                    {"org_id": org_id, "name": name, "tier": tier},
                )
                org_row = cur.fetchone()
                cur.execute(
                    "INSERT INTO identity_bindings (binding_id, external_authority, external_subject, "
                    "platform_tenant_id, platform_user_id, role) VALUES "
                    "(%(binding_id)s, %(authority)s, %(subject)s, %(org_id)s, %(user_id)s, 'owner')",
                    {"binding_id": binding_id, "authority": external_authority,
                     "subject": external_subject, "org_id": org_id, "user_id": user_id},
                )
                return Org.from_row(org_row)
    except UniqueViolation as exc:
        raise ValueError("verified external subject already has a platform identity binding") from exc


def ensure_org_with_identity(
    name: str,
    external_authority: str,
    external_subject: str,
    *,
    tier: str = "hosted_starter",
) -> tuple[Org, bool]:
    """Resolve one identity-owned org, or atomically create it.

    Org names are display data, not global tenant lookup keys. An existing
    identity binding is reusable only when its active org has the requested
    normalized name. This makes a retry after a lost response safe without a
    cross-tenant name lookup.
    """
    requested = name.strip().casefold()
    existing = resolve_active_identity_binding(external_authority, external_subject)
    if existing is not None:
        org = get_org(existing.platform_tenant_id)
        if org is None or org.status != "active" or org.name.strip().casefold() != requested:
            raise ValueError("This identity is already assigned to a workspace. Contact your workspace administrator for authorized provisioning or access recovery.")
        return org, False
    try:
        return create_org_with_identity(
            name, external_authority, external_subject, tier=tier,
        ), True
    except ValueError:
        existing = resolve_active_identity_binding(external_authority, external_subject)
        if existing is None:
            raise
        org = get_org(existing.platform_tenant_id)
        if org is None or org.status != "active" or org.name.strip().casefold() != requested:
            raise ValueError("This identity is already assigned to a workspace. Contact your workspace administrator for authorized provisioning or access recovery.")
        return org, False


def create_project(
    org_id: uuid.UUID,
    name: str,
    *,
    authority_mode: Optional[str] = None,
) -> Project:
    if authority_mode is not None and authority_mode not in AUTHORITY_MODES:
        raise ValueError(f"authority_mode must be one of {AUTHORITY_MODES}")
    project_id = new_uuid()
    with cursor() as cur:
        cur.execute(
            "INSERT INTO projects (project_id, org_id, name) "
            "VALUES (%(project_id)s, %(org_id)s, %(name)s) "
            "RETURNING project_id, org_id, name, status, created_at, updated_at, "
            "deleted_at, purge_requested_at, purge_completed_at",
            {"project_id": project_id, "org_id": org_id, "name": name},
        )
        project = Project.from_row(cur.fetchone())
        if authority_mode is not None:
            cur.execute(
                "INSERT INTO project_authority_modes "
                "(org_id, project_id, authority_mode, selected_by) "
                "VALUES (%(org_id)s, %(project_id)s, %(authority_mode)s, 'server')",
                {
                    "org_id": org_id,
                    "project_id": project_id,
                    "authority_mode": authority_mode,
                },
            )
        return project


def _grant_creator_project_membership(
    cur: Any, org_id: uuid.UUID, project_id: uuid.UUID, binding_id: uuid.UUID,
) -> None:
    """Give a project's creator the membership its lifecycle authority requires.

    Project authority is membership-only by design (project_lifecycle
    ._require_project_role: tenant identity "never grants authority over every
    project in that tenant"), so a project row written WITHOUT this row can never
    be deleted, exported, cloned, or membership-managed by anyone at all --
    its creator included. Mirrors create_blank_project: the project role is the
    creator's own tenant role, and the creator is its own inviter.

    Fails closed: no active tenant binding -> PermissionError, and no membership.
    Never resurrects a revoked membership -- an existing row of ANY status
    (including one this org deliberately revoked) is left exactly as it is, so
    the get-or-create replay path can backfill a genuine orphan without handing
    a removed member their access back.
    """
    cur.execute(
        "SELECT role FROM identity_bindings "
        "WHERE platform_tenant_id = %(org_id)s AND binding_id = %(binding_id)s "
        "AND status = 'active' FOR SHARE",
        {"org_id": org_id, "binding_id": binding_id},
    )
    row = cur.fetchone()
    if row is None:
        raise PermissionError("creator has no active identity binding in this organization")
    cur.execute(
        "SELECT membership_id FROM project_member_bindings "
        "WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
        "AND binding_id = %(binding_id)s FOR UPDATE",
        {"org_id": org_id, "project_id": project_id, "binding_id": binding_id},
    )
    if cur.fetchone() is not None:
        return
    cur.execute(
        "INSERT INTO project_member_bindings "
        "(membership_id, org_id, project_id, binding_id, role, invited_by_binding_id) "
        "VALUES (%(membership_id)s, %(org_id)s, %(project_id)s, %(binding_id)s, "
        "%(role)s, %(binding_id)s) "
        # A concurrent creator of the same name may have raced an active row past
        # the FOR UPDATE probe above; keep theirs rather than raise a 500.
        "ON CONFLICT (org_id, project_id, binding_id) WHERE status = 'active' "
        "DO NOTHING",
        {
            "membership_id": new_uuid(),
            "org_id": org_id,
            "project_id": project_id,
            "binding_id": binding_id,
            "role": str(row["role"]),
        },
    )


def get_or_create_project(
    org_id: uuid.UUID,
    name: str,
    *,
    authority_mode: Optional[str] = None,
    creator_binding_id: Optional[uuid.UUID] = None,
) -> tuple[Project, bool]:
    """Create one active normalized project name per org, or replay its UUID.

    ``creator_binding_id`` is the actor accountable for the project. When given,
    that actor's project membership is written in the SAME transaction as the
    project insert, because project lifecycle authority is membership-only and a
    project without it is permanently unmanageable. It is None only where no
    identity was proven (the auth-off dev seam), which keeps that path unchanged.
    """
    if authority_mode is not None and authority_mode not in AUTHORITY_MODES:
        raise ValueError(f"authority_mode must be one of {AUTHORITY_MODES}")
    project_id = new_uuid()
    columns = (
        "project_id, org_id, name, status, created_at, updated_at, "
        "deleted_at, purge_requested_at, purge_completed_at"
    )
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO projects (project_id, org_id, name) "
                f"VALUES (%(project_id)s, %(org_id)s, %(name)s) "
                f"ON CONFLICT (org_id, (lower(btrim(name)))) "
                f"WHERE status = 'active' AND deleted_at IS NULL DO NOTHING "
                f"RETURNING {columns}",
                {"project_id": project_id, "org_id": org_id, "name": name},
            )
            row = cur.fetchone()
            created = row is not None
            if row is None:
                cur.execute(
                    f"SELECT {columns} FROM projects "
                    "WHERE org_id = %(org_id)s AND status = 'active' "
                    "AND deleted_at IS NULL AND lower(btrim(name)) = lower(btrim(%(name)s))",
                    {"org_id": org_id, "name": name},
                )
                row = cur.fetchone()
            if row is None:
                raise RuntimeError("project bootstrap did not resolve an active project")
            project = Project.from_row(row)
            if created and authority_mode is not None:
                cur.execute(
                    "INSERT INTO project_authority_modes "
                    "(org_id, project_id, authority_mode, selected_by) "
                    "VALUES (%(org_id)s, %(project_id)s, %(authority_mode)s, 'server')",
                    {"org_id": org_id, "project_id": project.project_id,
                     "authority_mode": authority_mode},
                )
            elif authority_mode is not None:
                cur.execute(
                    "SELECT COALESCE("
                    "(SELECT authority_mode FROM live_project_authority_modes "
                    " WHERE org_id = %(org_id)s AND project_id = %(project_id)s), "
                    "(SELECT authority_mode FROM tenant_authority_modes WHERE org_id = %(org_id)s), "
                    "'legacy_sqlite') AS authority_mode",
                    {"org_id": org_id, "project_id": project.project_id},
                )
                if cur.fetchone()["authority_mode"] != authority_mode:
                    raise ValueError("existing project authority mode does not match bootstrap policy")
            if creator_binding_id is not None:
                # Same transaction as the project insert: the project row and the
                # membership that makes it manageable commit together or not at all.
                _grant_creator_project_membership(
                    cur, org_id, project.project_id, creator_binding_id,
                )
            return project, created


# --------------------------------------------------------------------------- #
# Server-owned authority and verified external identity binding
# --------------------------------------------------------------------------- #
def set_tenant_authority_mode(org_id: uuid.UUID, authority_mode: str) -> None:
    """Server control-plane write; requests have no route to select this value."""
    if authority_mode not in AUTHORITY_MODES:
        raise ValueError(f"authority_mode must be one of {AUTHORITY_MODES}")
    with cursor() as cur:
        cur.execute(
            "INSERT INTO tenant_authority_modes (org_id, authority_mode, selected_by) "
            "VALUES (%(org_id)s, %(authority_mode)s, 'server') "
            "ON CONFLICT (org_id) DO UPDATE SET authority_mode = EXCLUDED.authority_mode, "
            "selected_by = 'server', selected_at = NOW()",
            {"org_id": org_id, "authority_mode": authority_mode},
        )


def set_project_authority_mode(org_id: uuid.UUID, project_id: uuid.UUID, authority_mode: str) -> None:
    """Select a project's authority. Fails closed on a project that is not live.

    Selecting FROM live_projects rather than VALUES(...) is what makes the write
    impossible for a soft-deleted project: the previous unconditional upsert
    would happily create or resurrect an authority row for a project nobody can
    read, which is precisely the orphan shape found on staging 2026-08-28.
    """
    if authority_mode not in AUTHORITY_MODES:
        raise ValueError(f"authority_mode must be one of {AUTHORITY_MODES}")
    with cursor() as cur:
        cur.execute(
            "INSERT INTO project_authority_modes (org_id, project_id, authority_mode, selected_by) "
            "SELECT p.org_id, p.project_id, %(authority_mode)s, 'server' FROM live_projects p "
            "WHERE p.org_id = %(org_id)s AND p.project_id = %(project_id)s "
            "ON CONFLICT (org_id, project_id) DO UPDATE SET authority_mode = EXCLUDED.authority_mode, "
            "selected_by = 'server', selected_at = NOW()",
            {"org_id": org_id, "project_id": project_id, "authority_mode": authority_mode},
        )
        if cur.rowcount != 1:
            raise _project_absence(cur, org_id, project_id)


def get_authority_mode(org_id: uuid.UUID, project_id: uuid.UUID) -> str:
    """Resolve exactly one authority; absent cutover deliberately means legacy.

    Both arms are live-project scoped. The project arm reads
    live_project_authority_modes, so an orphan authority row left behind by a
    soft delete is invisible. The TENANT arm needs its own guard because
    tenant_authority_modes has no project dimension: without the EXISTS it would
    happily answer 'postgres_canonical' for a project that no longer exists, and
    the canonical write paths gated by _require_postgres_authority would let a
    write through into a deleted project. A non-live project resolves to
    'legacy_sqlite', which is this module's documented fail-closed answer.
    """
    with cursor() as cur:
        cur.execute(
            "SELECT COALESCE("
            "(SELECT authority_mode FROM live_project_authority_modes "
            " WHERE org_id = %(org_id)s AND project_id = %(project_id)s), "
            "(SELECT tam.authority_mode FROM tenant_authority_modes tam "
            " WHERE tam.org_id = %(org_id)s AND EXISTS "
            " (SELECT 1 FROM live_projects lp WHERE lp.org_id = %(org_id)s "
            "  AND lp.project_id = %(project_id)s)), "
            "'legacy_sqlite') AS authority_mode",
            {"org_id": org_id, "project_id": project_id},
        )
        row = cur.fetchone()
    return row["authority_mode"]


def _require_postgres_authority(org_id: uuid.UUID, project_id: uuid.UUID) -> None:
    if get_authority_mode(org_id, project_id) != "postgres_canonical":
        raise RuntimeError("canonical ledger is unavailable while authority is legacy_sqlite")


def create_identity_binding(org_id: uuid.UUID, external_authority: str, external_subject: str,
                            platform_user_id: Optional[uuid.UUID] = None, *,
                            role: str = "owner") -> IdentityBinding:
    """Bind a verified external subject to one platform tenant/user.

    Trusted server-side callers must independently establish authorization and
    the intended active organization and role; a token's org hint grants no
    authority. There is intentionally no browser-facing binding API.
    """
    if not external_authority or not external_subject:
        raise ValueError("external authority and subject are required")
    if role not in {"owner", "editor", "reviewer", "read_only"}:
        raise ValueError("role must be owner, editor, reviewer, or read_only")
    with cursor() as cur:
        return _create_identity_binding_on_cursor(
            cur, org_id, external_authority, external_subject, platform_user_id, role=role)


def _create_identity_binding_on_cursor(
    cur, org_id: uuid.UUID, external_authority: str, external_subject: str,
    platform_user_id: Optional[uuid.UUID] = None, *, role: str = "owner",
    require_new: bool = False,
) -> IdentityBinding:
    """Use the caller's transaction; require_new refuses even same-org conflicts."""
    if not external_authority or not external_subject:
        raise ValueError("external authority and subject are required")
    if role not in {"owner", "editor", "reviewer", "read_only"}:
        raise ValueError("role must be owner, editor, reviewer, or read_only")
    cur.execute(
        "INSERT INTO identity_bindings (binding_id, external_authority, external_subject, "
        "platform_tenant_id, platform_user_id, role) VALUES (%(binding_id)s, %(authority)s, "
        "%(subject)s, %(org_id)s, %(user_id)s, %(role)s) "
        "ON CONFLICT (external_authority, external_subject) WHERE status = 'active' "
        "DO NOTHING "
        "RETURNING binding_id, external_authority, external_subject, platform_tenant_id, "
        "platform_user_id, status, created_at",
        {"binding_id": new_uuid(), "authority": external_authority,
         "subject": external_subject, "org_id": org_id,
         "user_id": platform_user_id or new_uuid(), "role": role},
    )
    row = cur.fetchone()
    if row is not None:
        return IdentityBinding.from_row(row)
    if require_new:
        raise ValueError("already_member")
    cur.execute(
        "SELECT binding_id, external_authority, external_subject, platform_tenant_id, "
        "platform_user_id, status, created_at FROM identity_bindings "
        "WHERE external_authority = %(authority)s AND external_subject = %(subject)s "
        "AND status = 'active'",
        {"authority": external_authority, "subject": external_subject},
    )
    row = cur.fetchone()
    existing = IdentityBinding.from_row(row) if row is not None else None
    if existing is None:  # pragma: no cover - concurrent revoke edge
        raise RuntimeError("identity binding conflict could not be resolved")
    if existing.platform_tenant_id != org_id:
        raise ValueError("verified external subject is already bound to another platform tenant")
    return existing


def bind_identity_pair(
    bindings: List[Dict[str, Any]], *, operator_subject: str,
    operator_role_revision: int, environment: str, idempotency_key: str,
) -> Dict[str, Any]:
    """Atomically bind exactly two verified Auth0 subjects as read-only users.

    The operator route validates the request shape. This store repeats every
    security-sensitive invariant inside one SERIALIZABLE transaction, locks
    tenants and subjects in stable order, preserves exact active rows, and
    writes only hashed target identity data to the audit record.
    """
    if len(bindings) != 2:
        raise ValueError("exactly two identity bindings are required")
    if not operator_subject or not environment or not idempotency_key:
        raise ValueError("operator, environment, and idempotency key are required")

    normalized = []
    for item in bindings:
        tenant_id = uuid.UUID(str(item["tenant_id"]))
        subject = str(item["subject"])
        if item.get("role") != "read_only":
            raise ValueError("identity binding role must be read_only")
        if not subject.startswith("auth0|") or len(subject) > 255:
            raise ValueError("a canonical Auth0 subject is required")
        normalized.append({"tenant_id": tenant_id, "subject": subject})
    if len({row["tenant_id"] for row in normalized}) != 2:
        raise ValueError("identity binding tenants must be distinct")
    if len({row["subject"] for row in normalized}) != 2:
        raise ValueError("identity binding subjects must be distinct")
    normalized.sort(key=lambda row: str(row["tenant_id"]))

    def operation(conn):
        with conn.cursor() as cur:
            cur.execute(
                "SELECT role, role_revision, status, environment "
                "FROM operator_principals WHERE subject = %(subject)s FOR UPDATE",
                {"subject": operator_subject},
            )
            principal = cur.fetchone()
            if (principal is None or principal["status"] != "active"
                    or principal["role"] != "operator"
                    or int(principal["role_revision"]) != int(operator_role_revision)
                    or principal["environment"] != environment):
                raise IdentityBindingPairPrincipalDrift("operator principal drift")

            tenant_ids = [row["tenant_id"] for row in normalized]
            cur.execute(
                "SELECT org_id, status FROM orgs "
                "WHERE org_id = ANY(%(tenant_ids)s) ORDER BY org_id FOR UPDATE",
                {"tenant_ids": tenant_ids},
            )
            tenants = cur.fetchall()
            if (len(tenants) != 2
                    or any(row["status"] != "active" for row in tenants)):
                raise IdentityBindingPairConflict("tenant pair is unavailable")

            # Cover absent binding rows. Sorted transaction-scoped advisory
            # locks make identical and conflicting pair requests deterministic.
            for subject in sorted(row["subject"] for row in normalized):
                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%(subject)s, 0))",
                    {"subject": subject},
                )

            subjects = [row["subject"] for row in normalized]
            cur.execute(
                "SELECT binding_id, external_subject, platform_tenant_id, "
                "platform_user_id, role FROM identity_bindings "
                "WHERE external_authority = 'auth0' "
                "AND external_subject = ANY(%(subjects)s) AND status = 'active' "
                "ORDER BY external_subject FOR UPDATE",
                {"subjects": subjects},
            )
            existing = {row["external_subject"]: row for row in cur.fetchall()}

            results = []
            for requested in normalized:
                row = existing.get(requested["subject"])
                if row is not None:
                    if (row["platform_tenant_id"] != requested["tenant_id"]
                            or row["role"] != "read_only"):
                        raise IdentityBindingPairConflict(
                            "identity binding conflicts with durable state")
                    results.append({
                        "tenant_id": requested["tenant_id"],
                        "binding_id": row["binding_id"],
                        "role": "read_only",
                        "state": "preserved",
                    })
                    continue

                binding_id = new_uuid()
                platform_user_id = uuid.uuid5(
                    uuid.NAMESPACE_URL, f"leaf:auth0:{requested['subject']}")
                cur.execute(
                    "INSERT INTO identity_bindings "
                    "(binding_id, external_authority, external_subject, "
                    "platform_tenant_id, platform_user_id, role) VALUES "
                    "(%(binding_id)s, 'auth0', %(subject)s, %(tenant_id)s, "
                    "%(user_id)s, 'read_only')",
                    {"binding_id": binding_id, "subject": requested["subject"],
                     "tenant_id": requested["tenant_id"],
                     "user_id": platform_user_id},
                )
                results.append({
                    "tenant_id": requested["tenant_id"],
                    "binding_id": binding_id,
                    "role": "read_only",
                    "state": "created",
                })

            target_hashes = sorted(
                hashlib.sha256(row["subject"].encode("utf-8")).hexdigest()
                for row in normalized
            )
            tenant_hashes = sorted(
                hashlib.sha256(str(row["tenant_id"]).encode("utf-8")).hexdigest()
                for row in normalized
            )
            audit_payload = {
                "idempotency_key_sha256": hashlib.sha256(
                    idempotency_key.encode("utf-8")).hexdigest(),
                "subject_sha256": target_hashes,
                "tenant_sha256": tenant_hashes,
            }
            args_hash = hashlib.sha256(
                json.dumps(audit_payload, sort_keys=True, separators=(",", ":"))
                .encode("utf-8")
            ).hexdigest()
            cur.execute(
                "INSERT INTO operator_security_audit "
                "(subject, action, decision, reason, args_hash, environment, extra) "
                "VALUES (%(operator_subject)s, 'operator.identity_bind_pair', "
                "'execute', %(reason)s, %(args_hash)s, %(environment)s, %(extra)s)",
                {"operator_subject": operator_subject,
                 "reason": ("pair_created" if any(
                     row["state"] == "created" for row in results)
                     else "pair_replayed"),
                 "args_hash": args_hash, "environment": environment,
                 "extra": Jsonb(audit_payload)},
            )
            return {"bindings": results}

    try:
        return run_transaction(operation, isolation="serializable")
    except UniqueViolation as exc:
        raise IdentityBindingPairConflict(
            "identity binding conflicts with durable state") from exc


def _lookup_active_identity_binding(external_authority: str, external_subject: str) -> Optional[IdentityBinding]:
    with cursor() as cur:
        cur.execute(
            "SELECT binding_id, external_authority, external_subject, platform_tenant_id, "
            "platform_user_id, status, created_at FROM identity_bindings "
            "WHERE external_authority = %(authority)s AND external_subject = %(subject)s "
            "AND status = 'active'",
            {"authority": external_authority, "subject": external_subject},
        )
        row = cur.fetchone()
    return IdentityBinding.from_row(row) if row else None


def resolve_active_identity_binding(external_authority: str, external_subject: str) -> Optional[IdentityBinding]:
    """Identity lookup used only after JWT verification; never accepts org hints."""
    return _lookup_active_identity_binding(external_authority, external_subject)


def active_identity_role(org_id: uuid.UUID, binding_id: uuid.UUID) -> Optional[str]:
    """Return an active binding's role only when it remains scoped to ``org_id``."""
    with cursor() as cur:
        cur.execute(
            "SELECT role FROM identity_bindings WHERE platform_tenant_id = %(org_id)s "
            "AND binding_id = %(binding_id)s AND status = 'active'",
            {"org_id": org_id, "binding_id": binding_id},
        )
        row = cur.fetchone()
    return row["role"] if row else None


# --------------------------------------------------------------------------- #
# Canonical immutable history / solve ledger.  These writers are only reachable
# after the server control plane selected postgres_canonical for the project.
# --------------------------------------------------------------------------- #
def append_history_operation(org_id: uuid.UUID, project_id: uuid.UUID, operation_type: str,
                             payload: Dict[str, Any], idempotency_key: str, *,
                             parent_operation_ids: Optional[List[uuid.UUID]] = None,
                             branch_name: Optional[str] = None) -> HistoryOperation:
    _require_postgres_authority(org_id, project_id)
    if not idempotency_key:
        raise ValueError("idempotency_key is required")
    normalized_parents = sorted({str(parent_id) for parent_id in parent_operation_ids or []})
    # Topology/ref semantics are intentionally compared separately from the
    # established content hash contract (operation type + payload).
    request_semantics = {"parentOperationIds": normalized_parents, "branchName": branch_name}
    digest_input = {"operationType": operation_type, "payload": payload}
    digest = canonical_hash("history-operation", digest_input)
    with connection() as conn:
        with conn.cursor() as cur:
            from .project_lifecycle import require_project_writable
            require_project_writable(org_id, project_id, cur=cur)
            cur.execute(
                "INSERT INTO history_operations (operation_id, org_id, project_id, operation_type, "
                "payload, idempotency_key, hash_algorithm, hash_canonicalization, hash_domain, hash_value) "
                "VALUES (%(id)s, %(org_id)s, %(project_id)s, %(type)s, %(payload)s, %(key)s, "
                "%(algorithm)s, %(canonicalization)s, %(domain)s, %(value)s) "
                "ON CONFLICT (org_id, project_id, idempotency_key) DO NOTHING "
                "RETURNING operation_id, org_id, project_id, operation_type, payload, idempotency_key, "
                "hash_algorithm, hash_canonicalization, hash_domain, hash_value",
                {"id": new_uuid(), "org_id": org_id, "project_id": project_id, "type": operation_type,
                 "payload": Jsonb(payload), "key": idempotency_key, **digest.to_dict()},
            )
            row = cur.fetchone()
            created = row is not None
            if not created:
                cur.execute(
                    "SELECT operation_id, org_id, project_id, operation_type, payload, idempotency_key, "
                    "hash_algorithm, hash_canonicalization, hash_domain, hash_value FROM history_operations "
                    "WHERE org_id = %(org_id)s AND project_id = %(project_id)s AND idempotency_key = %(key)s",
                    {"org_id": org_id, "project_id": project_id, "key": idempotency_key},
                )
                row = cur.fetchone()
            operation = HistoryOperation.from_row(row)
            if not created:
                if operation.content_hash.to_dict() != digest.to_dict():
                    raise ValueError("idempotency key already exists with different history input")
                cur.execute(
                    "SELECT parent_operation_id FROM history_edges WHERE org_id = %(org_id)s "
                    "AND project_id = %(project_id)s AND child_operation_id = %(operation_id)s "
                    "ORDER BY parent_operation_id",
                    {"org_id": org_id, "project_id": project_id, "operation_id": operation.operation_id},
                )
                stored_parents = [str(item["parent_operation_id"]) for item in cur.fetchall()]
                cur.execute(
                    "SELECT ref_name FROM branch_refs WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
                    "AND operation_id = %(operation_id)s ORDER BY sequence DESC LIMIT 1",
                    {"org_id": org_id, "project_id": project_id, "operation_id": operation.operation_id},
                )
                stored_ref = cur.fetchone()
                stored_semantics = {"parentOperationIds": stored_parents,
                                    "branchName": stored_ref["ref_name"] if stored_ref else None}
                if stored_semantics != request_semantics:
                    raise ValueError("idempotency key already exists with different history topology or branch")
                return operation
            for parent_id in normalized_parents:
                cur.execute(
                    "INSERT INTO history_edges (edge_id, org_id, project_id, parent_operation_id, child_operation_id) "
                    "SELECT %(edge_id)s, %(org_id)s, %(project_id)s, operation_id, %(child)s "
                    "FROM history_operations WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
                    "AND operation_id = %(parent)s",
                    {"edge_id": new_uuid(), "org_id": org_id, "project_id": project_id,
                     "parent": parent_id, "child": operation.operation_id},
                )
                if cur.rowcount != 1:
                    raise ValueError("parent operation is not owned by this project")
            if branch_name:
                cur.execute(
                    "SELECT 1 FROM projects WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
                    "FOR UPDATE",
                    {"org_id": org_id, "project_id": project_id},
                )
                cur.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 AS sequence FROM branch_refs "
                    "WHERE org_id = %(org_id)s AND project_id = %(project_id)s AND ref_name = %(name)s",
                    {"org_id": org_id, "project_id": project_id, "name": branch_name},
                )
                next_sequence = cur.fetchone()["sequence"]
                cur.execute(
                    "INSERT INTO branch_refs (ref_id, org_id, project_id, ref_name, sequence, operation_id) "
                    "VALUES (%(id)s, %(org_id)s, %(project_id)s, %(name)s, %(sequence)s, %(operation_id)s)",
                    {"id": new_uuid(), "org_id": org_id, "project_id": project_id, "name": branch_name,
                     "sequence": next_sequence, "operation_id": operation.operation_id},
                )
            _insert_outbox(cur, org_id, project_id, "history_operation", operation.operation_id,
                           "history.operation.appended", {"operationId": str(operation.operation_id)})
            return operation


def append_solve_record(org_id: uuid.UUID, project_id: uuid.UUID, payload: Dict[str, Any],
                        idempotency_key: str) -> SolveRecord:
    _require_postgres_authority(org_id, project_id)
    if not idempotency_key:
        raise ValueError("idempotency_key is required")
    digest = canonical_hash("solve-record", payload)
    with connection() as conn:
        with conn.cursor() as cur:
            from .project_lifecycle import require_project_writable
            require_project_writable(org_id, project_id, cur=cur)
            cur.execute(
                "INSERT INTO solve_records (solve_id, org_id, project_id, payload, idempotency_key, "
                "hash_algorithm, hash_canonicalization, hash_domain, hash_value) "
                "VALUES (%(id)s, %(org_id)s, %(project_id)s, %(payload)s, %(key)s, %(algorithm)s, "
                "%(canonicalization)s, %(domain)s, %(value)s) "
                "ON CONFLICT (org_id, project_id, idempotency_key) DO NOTHING "
                "RETURNING solve_id, org_id, project_id, payload, idempotency_key, hash_algorithm, "
                "hash_canonicalization, hash_domain, hash_value",
                {"id": new_uuid(), "org_id": org_id, "project_id": project_id,
                 "payload": Jsonb(payload), "key": idempotency_key, **digest.to_dict()},
            )
            row = cur.fetchone()
            created = row is not None
            if not created:
                cur.execute(
                    "SELECT solve_id, org_id, project_id, payload, idempotency_key, hash_algorithm, "
                    "hash_canonicalization, hash_domain, hash_value FROM solve_records "
                    "WHERE org_id = %(org_id)s AND project_id = %(project_id)s AND idempotency_key = %(key)s",
                    {"org_id": org_id, "project_id": project_id, "key": idempotency_key},
                )
                row = cur.fetchone()
            solve = SolveRecord.from_row(row)
            if not created and solve.content_hash.to_dict() != digest.to_dict():
                raise ValueError("idempotency key already exists with different solve input")
            if created:
                _insert_outbox(cur, org_id, project_id, "solve_record", solve.solve_id,
                               "solve.recorded", {"solveId": str(solve.solve_id)})
            return solve


def _insert_outbox(cur: Any, org_id: uuid.UUID, project_id: uuid.UUID, aggregate_type: str,
                   aggregate_id: uuid.UUID, event_type: str, payload: Dict[str, Any]) -> None:
    cur.execute(
        "INSERT INTO outbox_entries (outbox_id, org_id, project_id, aggregate_type, aggregate_id, "
        "event_type, payload) VALUES (%(id)s, %(org_id)s, %(project_id)s, %(aggregate_type)s, "
        "%(aggregate_id)s, %(event_type)s, %(payload)s) ON CONFLICT DO NOTHING",
        {"id": new_uuid(), "org_id": org_id, "project_id": project_id,
         "aggregate_type": aggregate_type, "aggregate_id": aggregate_id,
         "event_type": event_type, "payload": Jsonb(payload)},
    )


def _get_history_operation(org_id: uuid.UUID, operation_id: uuid.UUID) -> Optional[HistoryOperation]:
    with cursor() as cur:
        cur.execute(
            "SELECT operation_id, org_id, project_id, operation_type, payload, idempotency_key, "
            "hash_algorithm, hash_canonicalization, hash_domain, hash_value FROM history_operations "
            "WHERE org_id = %(org_id)s AND operation_id = %(operation_id)s",
            {"org_id": org_id, "operation_id": operation_id},
        )
        row = cur.fetchone()
    return HistoryOperation.from_row(row) if row else None


def verify_history_operation(org_id: uuid.UUID, operation_id: uuid.UUID) -> bool:
    operation = _get_history_operation(org_id, operation_id)
    return operation is not None and verify_canonical_hash(
        "history-operation",
        {"operationType": operation.operation_type, "payload": operation.payload},
        operation.content_hash.to_dict(),
    )


def _get_solve_record(org_id: uuid.UUID, solve_id: uuid.UUID) -> Optional[SolveRecord]:
    with cursor() as cur:
        cur.execute(
            "SELECT solve_id, org_id, project_id, payload, idempotency_key, hash_algorithm, "
            "hash_canonicalization, hash_domain, hash_value FROM solve_records "
            "WHERE org_id = %(org_id)s AND solve_id = %(solve_id)s",
            {"org_id": org_id, "solve_id": solve_id},
        )
        row = cur.fetchone()
    return SolveRecord.from_row(row) if row else None


def verify_solve_record(org_id: uuid.UUID, solve_id: uuid.UUID) -> bool:
    solve = _get_solve_record(org_id, solve_id)
    return solve is not None and verify_canonical_hash(
        "solve-record", solve.payload, solve.content_hash.to_dict())


def create_drawing_artifact(org_id: uuid.UUID, project_id: uuid.UUID,
                            name: str = "Primary drawing") -> DrawingArtifact:
    if not name or len(name) > 200:
        raise ValueError("drawing name must contain 1 to 200 characters")
    with cursor() as cur:
        cur.execute(
            "INSERT INTO drawing_artifacts (drawing_id, project_id, org_id, name) "
            "SELECT %(drawing_id)s, p.project_id, p.org_id, %(name)s FROM live_projects p "
            "WHERE p.project_id = %(project_id)s AND p.org_id = %(org_id)s "
            "ON CONFLICT (project_id, name) DO UPDATE SET name = EXCLUDED.name "
            "RETURNING drawing_id, project_id, org_id, name, status, created_at",
            {"drawing_id": new_uuid(), "project_id": project_id, "org_id": org_id,
             "name": name},
        )
        row = cur.fetchone()
        if row is None:
            raise _project_absence(cur, org_id, project_id)
        return DrawingArtifact.from_row(row)


class DrawingPublicationRequired(ValueError):
    reason_code = "SIP_R2_PUBLICATION_REQUIRED"

    def __init__(self):
        super().__init__(self.reason_code)


def create_drawing_version(org_id: uuid.UUID, project_id: uuid.UUID, *,
                           drawing_id: Optional[uuid.UUID] = None,
                           oss_object: Optional[str] = None,
                           intake_ref: Optional[str] = None,
                           created_by: Optional[str] = None) -> DrawingVersion:
    """Bootstrap an empty artifact; successors require fenced publication."""
    with connection() as conn:
        with conn.cursor() as cur:
            # Liveness is asserted ONCE, up front, for every branch below.
            # Guarding only the create-the-artifact branch (as this did before)
            # left the far more common path unguarded: a project soft-deleted
            # AFTER its drawing artifact existed accepted new versions silently.
            # FOR SHARE holds the project row against a concurrent soft-delete
            # for the rest of this transaction, so the check cannot go stale
            # between here and the INSERT.
            cur.execute(
                "SELECT 1 FROM live_projects "
                "WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
                "FOR SHARE",
                {"org_id": org_id, "project_id": project_id},
            )
            if cur.fetchone() is None:
                raise _project_absence(cur, org_id, project_id)
            if drawing_id is None:
                cur.execute(
                    "SELECT drawing_id FROM drawing_artifacts "
                    "WHERE project_id = %(project_id)s AND org_id = %(org_id)s "
                    "AND status = 'active' ORDER BY created_at, drawing_id LIMIT 1",
                    {"project_id": project_id, "org_id": org_id},
                )
                artifact = cur.fetchone()
                if artifact is None:
                    drawing_id = new_uuid()
                    cur.execute(
                        "INSERT INTO drawing_artifacts "
                        "(drawing_id, project_id, org_id, name) "
                        "SELECT %(drawing_id)s, project_id, org_id, 'Primary drawing' "
                        "FROM live_projects WHERE project_id = %(project_id)s "
                        "AND org_id = %(org_id)s ON CONFLICT (project_id, name) DO NOTHING",
                        {"drawing_id": drawing_id, "project_id": project_id, "org_id": org_id},
                    )
                    cur.execute(
                        "SELECT drawing_id FROM drawing_artifacts WHERE org_id = %(org_id)s "
                        "AND project_id = %(project_id)s AND name = 'Primary drawing'",
                        {"org_id": org_id, "project_id": project_id},
                    )
                    drawing_id = cur.fetchone()["drawing_id"]
                else:
                    drawing_id = artifact["drawing_id"]
            cur.execute(
                "SELECT drawing_id FROM drawing_artifacts WHERE drawing_id = %(drawing_id)s "
                "AND project_id = %(project_id)s AND org_id = %(org_id)s "
                "AND status = 'active' FOR UPDATE",
                {"drawing_id": drawing_id, "project_id": project_id, "org_id": org_id},
            )
            if cur.fetchone() is None:
                raise ValueError("drawing artifact not found")
            # next seq, scoped to the owning org (guards against cross-org project_id)
            cur.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM drawing_versions "
                "WHERE drawing_id = %(drawing_id)s AND project_id = %(project_id)s "
                "AND org_id = %(org_id)s",
                {"drawing_id": drawing_id, "project_id": project_id, "org_id": org_id},
            )
            next_seq = cur.fetchone()["next_seq"]
            if next_seq != 1:
                raise DrawingPublicationRequired()
            cur.execute(
                "INSERT INTO drawing_versions "
                "(version_id, drawing_id, project_id, org_id, seq, oss_object, intake_ref, created_by) "
                "VALUES (%(version_id)s, %(drawing_id)s, %(project_id)s, %(org_id)s, %(seq)s, "
                "%(oss_object)s, %(intake_ref)s, %(created_by)s) "
                "RETURNING version_id, drawing_id, project_id, org_id, seq, oss_object, intake_ref, "
                "created_by, provenance, idempotency_key, created_at, deleted_at, "
                "purge_requested_at, purge_completed_at",
                {
                    "version_id": new_uuid(), "drawing_id": drawing_id,
                    "project_id": project_id, "org_id": org_id,
                    "seq": next_seq, "oss_object": oss_object, "intake_ref": intake_ref,
                    "created_by": created_by,
                },
            )
            return DrawingVersion.from_row(cur.fetchone())


def _disambiguated_import_name(name: str, drawing_id: uuid.UUID) -> str:
    """A stable display name for an upload whose own name is taken in its project.

    Deterministic in (name, drawing_id), at most 200 characters, extension kept.
    """
    tag = f" ({uuid.UUID(str(drawing_id)).hex[:8]})"
    stem, dot, extension = name.rpartition(".")
    if not dot or not stem or len(extension) > 16:
        stem, suffix = name, ""
    else:
        suffix = "." + extension
    return stem[:200 - len(tag) - len(suffix)].rstrip() + tag + suffix


def import_ready_account_upload(
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    *,
    source_drawing_id: str,
    source_version: int,
    name: str,
    idempotency_key: str,
    actor_binding_id: uuid.UUID,
) -> tuple[DrawingVersion, bool]:
    """Adopt one server-verified ready account upload into a canonical project.

    The request supplies only source identity and a display name. Object refs,
    digests, tenant identity, actor identity, and provenance all come from
    server-owned PostgreSQL rows. A ready upload is the current proof that both
    the immutable object and fenced intake cache were published. Migration 0016
    does not persist an intake digest, so this contract records that exact proof
    boundary instead of inventing one.
    """
    key = str(idempotency_key or "").strip()
    if not key or len(key) > 200:
        raise DrawingImportConflict("idempotency key must contain 1 to 200 characters")
    if not name or len(name) > 200:
        raise DrawingImportConflict("drawing name must contain 1 to 200 characters")
    if isinstance(source_version, bool) or source_version < 1:
        raise DrawingImportConflict("source version must be a positive integer")
    if not is_account_upload_source_id(source_drawing_id):
        raise DrawingImportUnavailable(
            "project or source account upload is unavailable")

    # New account upload receipts are already canonical UUIDs. Legacy account
    # receipts used the external ``u-<10 hex>`` namespace, so map those to one
    # stable tenant-scoped canonical UUID without changing their source lookup.
    canonical_drawing_id = (
        uuid.uuid5(org_id, f"account_upload:{source_drawing_id}")
        if _ACCOUNT_UPLOAD_ID_RE.fullmatch(source_drawing_id)
        else uuid.UUID(source_drawing_id)
    )

    fingerprint_input = {
        "actor_binding_id": str(actor_binding_id),
        "name": name,
        "org_id": str(org_id),
        "project_id": str(project_id),
        "source_drawing_id": str(source_drawing_id),
        "source_version": int(source_version),
    }
    fingerprint = hashlib.sha256(json.dumps(
        fingerprint_input, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()

    columns = (
        "version_id, drawing_id, project_id, org_id, seq, oss_object, intake_ref, "
        "created_by, provenance, idempotency_key, created_at, deleted_at, "
        "purge_requested_at, purge_completed_at"
    )

    def operation(conn):
        with conn.cursor() as cur:
            from .project_lifecycle import LifecycleConflict, require_project_writable
            try:
                require_project_writable(org_id, project_id, cur=cur)
            except LifecycleConflict as exc:
                raise DrawingImportConflict(str(exc)) from None
            # The project row is the serialization point for concurrent imports.
            # Authority is server-owned and cannot be selected by request data.
            cur.execute(
                "SELECT p.project_id FROM projects p "
                "WHERE p.org_id = %(org_id)s AND p.project_id = %(project_id)s "
                "AND p.status = 'active' AND p.deleted_at IS NULL "
                "AND COALESCE((SELECT authority_mode FROM live_project_authority_modes "
                "WHERE org_id = p.org_id AND project_id = p.project_id), "
                "(SELECT authority_mode FROM tenant_authority_modes WHERE org_id = p.org_id), "
                "'legacy_sqlite') = 'postgres_canonical' FOR UPDATE",
                {"org_id": org_id, "project_id": project_id},
            )
            if cur.fetchone() is None:
                raise DrawingImportUnavailable(
                    "project or source account upload is unavailable")

            cur.execute(
                "SELECT role FROM identity_bindings "
                "WHERE platform_tenant_id = %(org_id)s AND binding_id = %(binding_id)s "
                "AND status = 'active'",
                {"org_id": org_id, "binding_id": actor_binding_id},
            )
            actor = cur.fetchone()
            if actor is None or actor["role"] not in {"owner", "editor"}:
                raise DrawingImportForbidden("platform role does not permit drawing import")

            cur.execute(
                f"SELECT {columns}, import_fingerprint FROM drawing_versions "
                "WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
                "AND idempotency_key = %(key)s",
                {"org_id": org_id, "project_id": project_id, "key": key},
            )
            replay = cur.fetchone()
            if replay is not None:
                cur.execute(
                    "SELECT drawing_id FROM drawing_artifacts WHERE org_id = %(org_id)s "
                    "AND project_id = %(project_id)s AND drawing_id = %(drawing_id)s "
                    "AND status = 'active' FOR UPDATE",
                    {"org_id": org_id, "project_id": project_id,
                     "drawing_id": replay["drawing_id"]},
                )
                if cur.fetchone() is None or replay["deleted_at"] is not None:
                    raise DrawingImportUnavailable(
                        "project or source account upload is unavailable")
                if replay["import_fingerprint"] != fingerprint:
                    raise DrawingImportConflict(
                        "idempotency key already exists with different drawing import input")
                return DrawingVersion.from_row(replay), True

            tenant_id = str(org_id)
            cur.execute(
                "SELECT v.object_key, v.byte_count, v.content_sha256, "
                "v.intake_ref, v.intake_sha256, u.attempt, u.marker "
                "FROM drawing_store_versions v "
                "JOIN drawing_upload_attempts u "
                "ON u.tenant_id = v.tenant_id AND u.drawing_id = v.drawing_id "
                "WHERE v.tenant_id = %(org_id)s AND v.drawing_id = %(drawing_id)s "
                "AND v.version = %(source_version)s AND v.state = 'ready' "
                "AND u.status = 'ready' AND u.marker->>'tenant_kind' = 'account' "
                "AND u.marker->>'extracted_version' = %(source_version_text)s "
                "FOR UPDATE OF v, u",
                {"org_id": tenant_id, "drawing_id": str(source_drawing_id),
                 "source_version": source_version,
                 "source_version_text": str(source_version)},
            )
            source = cur.fetchone()
            if source is None:
                raise DrawingImportUnavailable(
                    "project or source account upload is unavailable")

            marker = source["marker"]
            marker_is_object = isinstance(marker, dict)
            upload_sha256 = marker.get("content_sha256") if marker_is_object else None
            marker_status = marker.get("status") if marker_is_object else None
            marker_attempt = marker.get("attempt") if marker_is_object else None
            marker_intake_ref = marker.get("intake_ref") if marker_is_object else None
            marker_intake_sha256 = (
                marker.get("intake_sha256") if marker_is_object else None)
            stored_sha256 = source["content_sha256"]
            expected_object_key = (
                f"tenants/{tenant_id}/drawings/{source_drawing_id}/"
                f"v/{source_version:08d}.dwg"
            )
            object_key = source["object_key"]
            expected_intake_ref = expected_object_key[:-4] + ".intake.json"
            intake_ref = source["intake_ref"]
            intake_sha256 = source["intake_sha256"]
            if (
                not isinstance(object_key, str)
                or object_key != expected_object_key
                or marker_status != "ready"
                or str(marker_attempt) != str(source["attempt"])
                or not isinstance(upload_sha256, str)
                or _SHA256_RE.fullmatch(upload_sha256) is None
                or not isinstance(stored_sha256, str)
                or _SHA256_RE.fullmatch(stored_sha256) is None
                or not isinstance(intake_ref, str)
                or intake_ref != expected_intake_ref
                or marker_intake_ref != intake_ref
                or not isinstance(intake_sha256, str)
                or _SHA256_RE.fullmatch(intake_sha256) is None
                or marker_intake_sha256 != intake_sha256
            ):
                raise DrawingImportUnavailable(
                    "project or source account upload is unavailable")
            provenance = {
                "schema": "leaf.drawing-import.v1",
                "source": {
                    "kind": "account_upload",
                    "tenant_id": tenant_id,
                    "drawing_id": str(source_drawing_id),
                    "version": source_version,
                    "upload_attempt": str(source["attempt"]),
                    "upload_content_sha256": upload_sha256,
                    "stored_object": {
                        "ref": object_key,
                        "sha256": stored_sha256,
                        "bytes": int(source["byte_count"]),
                    },
                    "intake": {
                        "ref": intake_ref,
                        "sha256": intake_sha256,
                        "proof": "ready_upload_after_fenced_cache_publication",
                    },
                },
                "imported_by_binding_id": str(actor_binding_id),
            }

            # A project names each drawing once, archived rows included. A different
            # upload of a same-named file is its own drawing, so it takes a stable
            # disambiguated name; the earlier drawing keeps its row and its name.
            disambiguated = _disambiguated_import_name(name, canonical_drawing_id)
            cur.execute(
                "SELECT 1 FROM drawing_artifacts WHERE project_id = %(project_id)s "
                "AND name = %(name)s AND drawing_id <> %(drawing_id)s LIMIT 1",
                {"project_id": project_id, "name": name, "drawing_id": canonical_drawing_id},
            )
            artifact_name = disambiguated if cur.fetchone() is not None else name

            # The deterministic canonical UUID prevents the same immutable
            # source upload from being attached to a different project.
            cur.execute(
                "INSERT INTO drawing_artifacts "
                "(drawing_id, project_id, org_id, name) "
                "VALUES (%(drawing_id)s, %(project_id)s, %(org_id)s, %(name)s) "
                "ON CONFLICT (drawing_id) DO NOTHING",
                {"drawing_id": canonical_drawing_id, "project_id": project_id,
                 "org_id": org_id, "name": artifact_name},
            )
            cur.execute(
                "SELECT drawing_id, project_id, name FROM drawing_artifacts "
                "WHERE org_id = %(org_id)s AND drawing_id = %(drawing_id)s "
                "AND status = 'active' FOR UPDATE",
                {"org_id": org_id, "drawing_id": canonical_drawing_id},
            )
            artifact = cur.fetchone()
            if (artifact is None or artifact["project_id"] != project_id
                    or artifact["name"] not in (name, disambiguated)):
                raise DrawingImportUnavailable(
                    "project or source account upload is unavailable")

            cur.execute(
                "SELECT 1 FROM drawing_versions WHERE org_id = %(org_id)s "
                "AND project_id = %(project_id)s AND drawing_id = %(drawing_id)s LIMIT 1",
                {"org_id": org_id, "project_id": project_id, "drawing_id": canonical_drawing_id},
            )
            if cur.fetchone() is not None:
                raise DrawingImportConflict("SIP_R2_PUBLICATION_REQUIRED")

            try:
                cur.execute(
                    "INSERT INTO drawing_versions "
                    "(version_id, drawing_id, project_id, org_id, seq, oss_object, intake_ref, "
                    "created_by, provenance, idempotency_key, import_fingerprint) "
                    "VALUES (%(version_id)s, %(drawing_id)s, %(project_id)s, %(org_id)s, "
                    "%(seq)s, %(oss_object)s, %(intake_ref)s, %(created_by)s, %(provenance)s, "
                    "%(key)s, %(fingerprint)s) RETURNING " + columns,
                    {"version_id": new_uuid(), "drawing_id": canonical_drawing_id,
                     "project_id": project_id, "org_id": org_id, "seq": source_version,
                     "oss_object": object_key, "intake_ref": intake_ref,
                     "created_by": str(actor_binding_id), "provenance": Jsonb(provenance),
                     "key": key, "fingerprint": fingerprint},
                )
            except UniqueViolation as exc:
                raise DrawingImportConflict(
                    "source drawing version is already attached to a canonical project") from exc
            return DrawingVersion.from_row(cur.fetchone()), False

    return run_transaction(operation, isolation="serializable")


def create_job(org_id: uuid.UUID, project_id: uuid.UUID, kind: str, *,
               tool_name: Optional[str] = None,
               params: Optional[Dict[str, Any]] = None,
               spine_ref: Optional[str] = None,
               input_version_id: Optional[uuid.UUID] = None) -> Job:
    with cursor() as cur:
        from .project_lifecycle import require_project_writable
        require_project_writable(org_id, project_id, cur=cur)
        cur.execute(
            "INSERT INTO jobs "
            "(job_id, project_id, org_id, kind, tool_name, params, spine_ref, input_version_id) "
            "VALUES (%(job_id)s, %(project_id)s, %(org_id)s, %(kind)s, %(tool_name)s, "
            "%(params)s, %(spine_ref)s, %(input_version_id)s) "
            "RETURNING job_id, project_id, org_id, kind, tool_name, status, spine_ref, "
            "params, result, input_version_id, output_version_id, cost_usd, created_at, updated_at, "
            "deleted_at, purge_requested_at, purge_completed_at",
            {
                "job_id": new_uuid(), "project_id": project_id, "org_id": org_id, "kind": kind,
                "tool_name": tool_name, "params": Jsonb(params) if params is not None else None,
                "spine_ref": spine_ref, "input_version_id": input_version_id,
            },
        )
        return Job.from_row(cur.fetchone())


_BUILT_TOOL_VERSION_RE = re.compile(r"^v([1-9][0-9]*)$")


def _next_built_tool_version(existing_versions: List[str]) -> str:
    max_n = 0
    for value in existing_versions:
        if isinstance(value, str):
            match = _BUILT_TOOL_VERSION_RE.fullmatch(value.strip())
            if match is not None:
                max_n = max(max_n, int(match.group(1)))
    if max_n > 0:
        return f"v{max_n + 1}"
    return f"v{len(existing_versions) + 1}"


def create_built_tool(org_id: uuid.UUID, project_id: uuid.UUID, name: str,
                      manifest: Dict[str, Any], *, version: str = "1.0.0",
                      source_ref: Optional[str] = None,
                      provenance: Optional[Dict[str, Any]] = None) -> BuiltTool:
    with cursor() as cur:
        from .project_lifecycle import require_project_writable
        require_project_writable(org_id, project_id, cur=cur)
        cur.execute(
            "INSERT INTO built_tools "
            "(tool_id, project_id, org_id, name, version, manifest, source_ref, provenance) "
            "VALUES (%(tool_id)s, %(project_id)s, %(org_id)s, %(name)s, %(version)s, "
            "%(manifest)s, %(source_ref)s, %(provenance)s) "
            "RETURNING tool_id, project_id, org_id, name, version, manifest, source_ref, "
            "provenance, created_at, deleted_at, purge_requested_at, purge_completed_at",
            {
                "tool_id": new_uuid(), "project_id": project_id, "org_id": org_id, "name": name,
                "version": version, "manifest": Jsonb(manifest),
                "source_ref": source_ref,
                "provenance": Jsonb(provenance) if provenance is not None else None,
            },
        )
        return BuiltTool.from_row(cur.fetchone())


def record_project_built_tool(
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    name: str,
    manifest: Dict[str, Any],
    *,
    version: Optional[str] = None,
    source_ref: Optional[str] = None,
    provenance: Optional[Dict[str, Any]] = None,
    activate: bool = True,
    conn: Optional[Any] = None,
) -> tuple[BuiltTool, bool]:
    """Idempotently record a project plugin version and optionally activate it.

    Locks the owning project row so concurrent version allocations (v1, v2, ...)
    serialize cleanly. When ``source_ref`` is already recorded for this
    ``(org_id, project_id)``, returns ``(existing_tool, False)`` without
    creating a duplicate row.
    """
    def operation(conn):
        with conn.cursor() as cur:
            from .project_lifecycle import LifecycleConflict, require_project_writable
            require_project_writable(org_id, project_id, cur=cur)
            cur.execute(
                "SELECT project_id FROM projects "
                "WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
                "AND deleted_at IS NULL FOR UPDATE",
                {"org_id": org_id, "project_id": project_id},
            )
            if source_ref is not None:
                cur.execute(
                    "SELECT tool_id, project_id, org_id, name, version, manifest, source_ref, "
                    "provenance, created_at, deleted_at, purge_requested_at, purge_completed_at "
                    "FROM built_tools "
                    "WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
                    "AND source_ref = %(source_ref)s AND deleted_at IS NULL "
                    "ORDER BY created_at DESC, tool_id DESC LIMIT 1",
                    {"org_id": org_id, "project_id": project_id, "source_ref": source_ref},
                )
                existing = cur.fetchone()
                if existing is not None:
                    return BuiltTool.from_row(existing), False
            if version is None:
                cur.execute(
                    "SELECT version FROM built_tools "
                    "WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
                    "AND name = %(name)s",
                    {"org_id": org_id, "project_id": project_id, "name": name},
                )
                resolved_version = _next_built_tool_version(
                    [r["version"] for r in cur.fetchall()]
                )
            else:
                resolved_version = version
            try:
                cur.execute(
                    "INSERT INTO built_tools "
                    "(tool_id, project_id, org_id, name, version, manifest, source_ref, provenance) "
                    "VALUES (%(tool_id)s, %(project_id)s, %(org_id)s, %(name)s, %(version)s, "
                    "%(manifest)s, %(source_ref)s, %(provenance)s) "
                    "RETURNING tool_id, project_id, org_id, name, version, manifest, source_ref, "
                    "provenance, created_at, deleted_at, purge_requested_at, purge_completed_at",
                    {
                        "tool_id": new_uuid(), "project_id": project_id, "org_id": org_id,
                        "name": name, "version": resolved_version, "manifest": Jsonb(manifest),
                        "source_ref": source_ref,
                        "provenance": Jsonb(provenance) if provenance is not None else None,
                    },
                )
            except UniqueViolation as exc:
                raise LifecycleConflict("built tool version already exists") from exc
            row = cur.fetchone()
            if activate:
                cur.execute(
                    "UPDATE projects SET active_built_tool_id = %(tool_id)s, updated_at = NOW() "
                    "WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
                    "AND deleted_at IS NULL",
                    {"tool_id": row["tool_id"], "org_id": org_id, "project_id": project_id},
                )
            return BuiltTool.from_row(row), True

    return operation(conn) if conn is not None else run_transaction(operation)


def activate_built_tool(
    org_id: uuid.UUID, project_id: uuid.UUID, tool_id: uuid.UUID,
) -> Optional[BuiltTool]:
    """Point ``projects.active_built_tool_id`` at a live tool owned by this project."""
    def operation(conn):
        with conn.cursor() as cur:
            from .project_lifecycle import require_project_writable
            require_project_writable(org_id, project_id, cur=cur)
            cur.execute(
                "SELECT tool_id, project_id, org_id, name, version, manifest, source_ref, "
                "provenance, created_at, deleted_at, purge_requested_at, purge_completed_at "
                "FROM built_tools "
                "WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
                "AND tool_id = %(tool_id)s AND deleted_at IS NULL",
                {"org_id": org_id, "project_id": project_id, "tool_id": tool_id},
            )
            row = cur.fetchone()
            if row is None:
                return None
            cur.execute(
                "UPDATE projects SET active_built_tool_id = %(tool_id)s, updated_at = NOW() "
                "WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
                "AND deleted_at IS NULL",
                {"tool_id": tool_id, "org_id": org_id, "project_id": project_id},
            )
            return BuiltTool.from_row(row)

    return run_transaction(operation)


# --------------------------------------------------------------------------- #
# reads — EVERY function below binds `WHERE org_id = %(org_id)s`
# --------------------------------------------------------------------------- #

def list_projects(org_id: uuid.UUID, *, archived: bool = False) -> List[Project] | List[Dict[str, Any]]:
    with cursor() as cur:
        cur.execute(
            "SELECT project_id, org_id, name, status, created_at, updated_at, "
            "deleted_at, purge_requested_at, purge_completed_at, archived_at, "
            "archived_at + INTERVAL '30 days' AS restore_until "
            "FROM projects WHERE org_id = %(org_id)s AND deleted_at IS NULL "
            "AND status = %(status)s "
            "ORDER BY created_at DESC",
            {"org_id": org_id, "status": "archived" if archived else "active"},
        )
        rows = cur.fetchall()
        if archived:
            return [dict(Project.from_row(r).to_dict(),
                         archived_at=r["archived_at"].isoformat() if r["archived_at"] else None,
                         restore_until=r["restore_until"].isoformat() if r["restore_until"] else None)
                    for r in rows]
        return [Project.from_row(r) for r in rows]


def get_org(org_id: uuid.UUID) -> Optional[Org]:
    """The caller's own org row (``org_id`` IS the scope: the verified caller org).

    Selects exactly the columns the pre-refactor GET /api/orgs/{id} query read,
    so that endpoint's response stays byte-identical (deletion/purge timestamps
    keep reading as null there; ``Org.from_row`` tolerates their absence)."""
    with cursor() as cur:
        cur.execute(
            "SELECT org_id, name, tier, account_class, status, created_at, offboarded_at "
            "FROM orgs WHERE org_id = %(org_id)s",
            {"org_id": org_id},
        )
        row = cur.fetchone()
        return Org.from_row(row) if row else None


def get_project(org_id: uuid.UUID, project_id: uuid.UUID) -> Optional[Project]:
    with cursor() as cur:
        cur.execute(
            "SELECT project_id, org_id, name, status, created_at, updated_at, "
            "deleted_at, purge_requested_at, purge_completed_at "
            "FROM projects WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
            "AND deleted_at IS NULL",
            {"org_id": org_id, "project_id": project_id},
        )
        row = cur.fetchone()
        return Project.from_row(row) if row else None


def get_drawing_version(
    org_id: uuid.UUID, project_id: uuid.UUID, version_id: uuid.UUID, *, conn=None,
) -> Optional[DrawingVersion]:
    """Read an exact live canonical version, optionally in a caller transaction."""
    def read(cur):
        cur.execute(
            "SELECT v.* FROM drawing_versions v "
            "JOIN live_projects p ON p.org_id = v.org_id AND p.project_id = v.project_id "
            "JOIN drawing_artifacts a ON a.org_id = v.org_id "
            "AND a.project_id = v.project_id AND a.drawing_id = v.drawing_id "
            "WHERE v.org_id = %(org_id)s AND v.project_id = %(project_id)s "
            "AND v.version_id = %(version_id)s AND v.deleted_at IS NULL "
            "AND a.status = 'active'",
            {"org_id": org_id, "project_id": project_id, "version_id": version_id},
        )
        row = cur.fetchone()
        return DrawingVersion.from_row(row) if row else None

    if conn is not None:
        with conn.cursor() as cur:
            return read(cur)
    with cursor() as cur:
        return read(cur)


def list_drawing_versions(org_id: uuid.UUID, project_id: uuid.UUID) -> List[DrawingVersion]:
    with cursor() as cur:
        cur.execute(
            "SELECT version_id, drawing_id, project_id, org_id, seq, oss_object, intake_ref, created_by, "
            "provenance, idempotency_key, created_at, deleted_at, purge_requested_at, "
            "purge_completed_at "
            "FROM drawing_versions "
            "WHERE org_id = %(org_id)s AND project_id = %(project_id)s AND deleted_at IS NULL "
            "ORDER BY seq ASC",
            {"org_id": org_id, "project_id": project_id},
        )
        return [DrawingVersion.from_row(r) for r in cur.fetchall()]


def list_drawing_artifacts(org_id: uuid.UUID, project_id: uuid.UUID) -> List[DrawingArtifact]:
    with cursor() as cur:
        cur.execute(
            "SELECT drawing_id, project_id, org_id, name, status, created_at "
            "FROM drawing_artifacts WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
            "ORDER BY created_at, drawing_id",
            {"org_id": org_id, "project_id": project_id},
        )
        return [DrawingArtifact.from_row(row) for row in cur.fetchall()]


def list_jobs(org_id: uuid.UUID, project_id: uuid.UUID) -> List[Job]:
    with cursor() as cur:
        cur.execute(
            "SELECT job_id, project_id, org_id, kind, tool_name, status, spine_ref, params, "
            "result, input_version_id, output_version_id, cost_usd, created_at, updated_at, "
            "deleted_at, purge_requested_at, purge_completed_at "
            "FROM jobs WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
            "AND deleted_at IS NULL "
            "ORDER BY created_at DESC",
            {"org_id": org_id, "project_id": project_id},
        )
        return [Job.from_row(r) for r in cur.fetchall()]


def get_job(org_id: uuid.UUID, job_id: uuid.UUID) -> Optional[Job]:
    with cursor() as cur:
        cur.execute(
            "SELECT job_id, project_id, org_id, kind, tool_name, status, spine_ref, params, "
            "result, input_version_id, output_version_id, cost_usd, created_at, updated_at, "
            "deleted_at, purge_requested_at, purge_completed_at "
            "FROM jobs WHERE org_id = %(org_id)s AND job_id = %(job_id)s "
            "AND deleted_at IS NULL",
            {"org_id": org_id, "job_id": job_id},
        )
        row = cur.fetchone()
        return Job.from_row(row) if row else None


def list_built_tools(org_id: uuid.UUID, project_id: uuid.UUID) -> List[BuiltTool]:
    with cursor() as cur:
        cur.execute(
            "SELECT tool_id, project_id, org_id, name, version, manifest, source_ref, "
            "provenance, created_at, deleted_at, purge_requested_at, purge_completed_at "
            "FROM built_tools "
            "WHERE org_id = %(org_id)s AND project_id = %(project_id)s AND deleted_at IS NULL "
            "ORDER BY created_at DESC",
            {"org_id": org_id, "project_id": project_id},
        )
        return [BuiltTool.from_row(r) for r in cur.fetchall()]


def get_active_built_tool(org_id: uuid.UUID, project_id: uuid.UUID) -> Optional[BuiltTool]:
    """Return the project's active built tool, falling back to the newest live row."""
    with cursor() as cur:
        cur.execute(
            "SELECT bt.tool_id, bt.project_id, bt.org_id, bt.name, bt.version, "
            "bt.manifest, bt.source_ref, bt.provenance, bt.created_at, "
            "bt.deleted_at, bt.purge_requested_at, bt.purge_completed_at "
            "FROM projects p "
            "JOIN built_tools bt ON bt.tool_id = p.active_built_tool_id "
            "AND bt.org_id = p.org_id AND bt.project_id = p.project_id "
            "WHERE p.org_id = %(org_id)s AND p.project_id = %(project_id)s "
            "AND p.deleted_at IS NULL AND bt.deleted_at IS NULL",
            {"org_id": org_id, "project_id": project_id},
        )
        row = cur.fetchone()
        if row is not None:
            return BuiltTool.from_row(row)
        cur.execute(
            "SELECT bt.tool_id, bt.project_id, bt.org_id, bt.name, bt.version, "
            "bt.manifest, bt.source_ref, bt.provenance, bt.created_at, "
            "bt.deleted_at, bt.purge_requested_at, bt.purge_completed_at "
            "FROM built_tools bt "
            "JOIN projects p ON p.org_id = bt.org_id AND p.project_id = bt.project_id "
            "WHERE bt.org_id = %(org_id)s AND bt.project_id = %(project_id)s "
            "AND p.deleted_at IS NULL AND bt.deleted_at IS NULL "
            "ORDER BY bt.created_at DESC, bt.tool_id DESC LIMIT 1",
            {"org_id": org_id, "project_id": project_id},
        )
        fallback = cur.fetchone()
        return BuiltTool.from_row(fallback) if fallback else None


def get_active_built_tool_id(org_id: uuid.UUID, project_id: uuid.UUID) -> Optional[uuid.UUID]:
    tool = get_active_built_tool(org_id, project_id)
    return tool.tool_id if tool is not None else None


def hydrate_project(org_id: uuid.UUID, project_id: uuid.UUID) -> Optional[Dict[str, Any]]:
    """Workspace hydration payload: the project plus its versions, jobs, and tools.

    Returns None when the project is not owned by ``org_id`` (-> API 404). Composes
    only org-scoped reads, so every array is org-isolated by construction.
    """
    project = get_project(org_id, project_id)
    if project is None:
        return None
    return {
        "project": project.to_dict(),
        "drawing_artifacts": [d.to_dict() for d in list_drawing_artifacts(org_id, project_id)],
        "drawing_versions": [v.to_dict() for v in list_drawing_versions(org_id, project_id)],
        "jobs": [j.to_dict() for j in list_jobs(org_id, project_id)],
        "built_tools": [t.to_dict() for t in list_built_tools(org_id, project_id)],
    }


# --------------------------------------------------------------------------- #
# deletion / compliance helpers (migration 0002; DELETION-OFFBOARDING-DESIGN.md)
#
# soft_delete_project = the routine, REVERSIBLE soft-delete (design sec 2): set
# deleted_at so the row drops out of every default read (WHERE deleted_at IS NULL)
# but is retained and recoverable. mark_purge_requested / mark_purge_completed
# bracket the gated, audited hard-PURGE-on-request window (design sec 3) on the org
# tombstone. All three are org-scoped writes (WHERE org_id = ...) — they never
# reach across tenants — and issue no SELECT, so the store-guard read invariants
# are unaffected.
# --------------------------------------------------------------------------- #

def soft_delete_project(org_id: uuid.UUID, project_id: uuid.UUID) -> bool:
    """Soft-delete a project the caller's org owns (idempotent, reversible).

    Sets ``deleted_at = NOW()`` only when the project is live (``deleted_at IS
    NULL``) AND owned by ``org_id``. Returns True if a live row was just hidden,
    False if it was already soft-deleted, unknown, or owned by another org. The
    underlying data is retained — recovery is ``UPDATE ... SET deleted_at = NULL``.
    """
    with cursor() as cur:
        cur.execute(
            "UPDATE projects SET deleted_at = NOW(), updated_at = NOW() "
            "WHERE org_id = %(org_id)s AND project_id = %(project_id)s "
            "AND deleted_at IS NULL",
            {"org_id": org_id, "project_id": project_id},
        )
        return cur.rowcount == 1


def mark_purge_requested(org_id: uuid.UUID) -> Optional[datetime]:
    """Stamp the hard-PURGE request time on the org tombstone (design sec 3, step 2).

    First-request-wins: ``purge_requested_at = COALESCE(purge_requested_at, NOW())``
    so re-invoking the purge does not move the audit window's opening edge. Returns
    the effective ``purge_requested_at`` (None only if the org row does not exist).
    """
    with cursor() as cur:
        cur.execute(
            "UPDATE orgs SET purge_requested_at = COALESCE(purge_requested_at, NOW()) "
            "WHERE org_id = %(org_id)s RETURNING purge_requested_at",
            {"org_id": org_id},
        )
        row = cur.fetchone()
        return row["purge_requested_at"] if row else None


def mark_purge_completed(org_id: uuid.UUID) -> Optional[datetime]:
    """Stamp the hard-PURGE completion time on the org tombstone (design sec 3, step 2).

    Set once the cascade across all sec-1 stores has finished. Returns the effective
    ``purge_completed_at`` (None only if the org row does not exist).
    """
    with cursor() as cur:
        cur.execute(
            "UPDATE orgs SET purge_completed_at = NOW() "
            "WHERE org_id = %(org_id)s RETURNING purge_completed_at",
            {"org_id": org_id},
        )
        row = cur.fetchone()
        return row["purge_completed_at"] if row else None
