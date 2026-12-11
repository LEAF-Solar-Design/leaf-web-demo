"""Map only a live, unclaimed trial guest to its own trial project actor.

Mirrors ``demo_actor``. Fails closed: a guest-shaped subject is resolved ONLY
through the ``leaf-trial`` identity authority in the Trial Service Org
(``LEAF_TRIAL_ORG_ID``), never through Auth0, and only while a fresh
read-only check shows an unexpired, unclaimed guest whose single active
``leaf-trial`` binding holds exactly one active membership: the guest's own
project. Any mismatch, including a claimed guest, refuses.
"""
from dataclasses import dataclass
import os
import re
from uuid import UUID

import platform_link

TRIAL_AUTHORITY = "leaf-trial"
TRIAL_ROLE = "editor"
# Same shape as studio_trial.GUEST_ID_RE (kept here so this module stays light).
GUEST_ID_RE = re.compile(r"guest-[0-9a-f]{16}")


class TrialActorUnavailable(Exception):
    """Infrastructure failed while resolving a trial actor."""


class TrialActorRefused(Exception):
    status_code = 403
    code = "trial_actor_refused"

    def __init__(self):
        super().__init__(self.code)


@dataclass(frozen=True)
class TrialActor:
    binding: object
    org_id: UUID
    project_id: UUID
    member_role: str
    guest_id: str
    session_id: str | None = None

    @property
    def binding_id(self):
        return self.binding.binding_id


def trial_org_id():
    """The configured Trial Service Org as a canonical UUID string, else None."""
    raw = (os.environ.get("LEAF_TRIAL_ORG_ID") or "").strip()
    try:
        return str(UUID(raw)) if raw else None
    except ValueError:
        return None


def is_guest_subject(subject) -> bool:
    return isinstance(subject, str) and GUEST_ID_RE.fullmatch(subject) is not None


def trial_context(org_id, guest_id, *, tier=None, backedge=False):
    """The server-side TenantContext for a guest's turn. Only callers that have
    already proven ``guest_id`` (the signed cookie, or the active turn's stored
    subject) may build one; the actor is still re-checked on every use."""
    import deps
    org = trial_org_id()
    if org is None or str(org_id) != org or not is_guest_subject(guest_id):
        raise TrialActorRefused()
    context = deps.TenantContext(org, org_id=org, tier=tier, subject=guest_id,
                                 backedge=bool(backedge), authority_resolved=True)
    context.verified_trial = True
    return context


def is_trial_context(context) -> bool:
    """True for any non-demo context whose subject is a guest id.

    A guest-shaped subject is never resolved through Auth0: routing it here
    makes every such caller pass (or fail) the trial check below."""
    from deps import TenantContext
    if not isinstance(context, TenantContext) or context.verified_demo is True:
        return False
    return getattr(context, "verified_trial", False) is True or is_guest_subject(context.subject)


def resolve_trial_actor(context) -> "TrialActor | None":
    """None for a non-trial context; a fresh actor or ``TrialActorRefused``."""
    if not is_trial_context(context):
        return None
    org = trial_org_id()
    guest_id = context.subject
    if (org is None or not is_guest_subject(guest_id) or context.authority_resolved is not True
            or str(context) != org
            or (context.org_id is not None and str(context.org_id) != org)):
        raise TrialActorRefused()

    def lookup(conn):
        # A refreshed durable record, never a cached actor, gates every observation.
        guests = conn.execute(
            "SELECT p.project_id, p.session_id FROM studio_guests g "
            "JOIN studio_guest_projects p ON p.guest_id = g.guest_id "
            "WHERE g.guest_id = %s AND g.claimed_at IS NULL "
            "AND g.claimed_by_org_id IS NULL AND g.expires_at > now()",
            (guest_id,)).fetchall()
        if len(guests) != 1:
            raise TrialActorRefused()
        project_id = UUID(str(guests[0]["project_id"]))
        rows = conn.execute(
            "SELECT * FROM identity_bindings WHERE external_authority = %s "
            "AND external_subject = %s AND status = 'active' AND revoked_at IS NULL",
            (TRIAL_AUTHORITY, guest_id)).fetchall()
        if len(rows) != 1:
            raise TrialActorRefused()
        binding = IdentityBinding.from_row(rows[0])
        if str(binding.platform_tenant_id) != org:
            raise TrialActorRefused()
        org_row = conn.execute(
            "SELECT org_id FROM orgs WHERE org_id = %s AND status = 'active'",
            (org,)).fetchone()
        if org_row is None:
            raise TrialActorRefused()
        # Exactly one active membership, and it is the guest's own project.
        members = conn.execute(
            "SELECT project_id, role FROM project_member_bindings WHERE org_id = %s "
            "AND binding_id = %s AND status = 'active' AND revoked_at IS NULL",
            (org, binding.binding_id)).fetchall()
        from leaf_platform.project_lifecycle import PROJECT_ROLES
        if (len(members) != 1 or UUID(str(members[0]["project_id"])) != project_id
                or members[0]["role"] not in PROJECT_ROLES):
            raise TrialActorRefused()
        return TrialActor(binding, UUID(org), project_id, members[0]["role"], guest_id,
                          str(guests[0]["session_id"]))

    try:
        platform_link._ensure_platform_package()
        from leaf_platform.models import IdentityBinding

        return platform_link.platform_db().run_transaction(lookup, read_only=True)
    except TrialActorRefused:
        raise
    except Exception as exc:
        raise TrialActorUnavailable() from exc


def guest_tier() -> str:
    """Current server-side tier for a live trial guest."""
    import studio_trial
    return (studio_trial.GUEST_TIER_AUTHORING if studio_trial.guest_authoring_allowed()
            else studio_trial.GUEST_TIER_NO_AUTHORING)


def resolve_trial_turn_authority(tenant_id: str, guest_id: str, *,
                                 session_id: str | None = None) -> tuple[str, str, TrialActor]:
    org = trial_org_id()
    if org is None or str(tenant_id) != org or not is_guest_subject(guest_id):
        raise TrialActorRefused()
    tier = guest_tier()
    actor = resolve_trial_actor(trial_context(org, guest_id, tier=tier, backedge=True))
    if actor is None or (session_id is not None and str(actor.session_id or "") != str(session_id)):
        raise TrialActorRefused()
    return org, tier, actor


def require_trial_project(actor, project_id, *, write=False):
    from leaf_platform.project_lifecycle import WRITE_ROLES
    try:
        same = UUID(str(project_id)) == actor.project_id
    except (ValueError, TypeError, AttributeError):
        same = False
    if not same or (write and actor.member_role not in WRITE_ROLES):
        raise TrialActorRefused()
