"""Full Studio discovery and personal access. No billing or project mutations."""

import os
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Literal, NamedTuple
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict

from . import db, deps


class Actor(NamedTuple):
    org_id: UUID
    binding_id: UUID
    subject_digest: str


_OPEN_RUNTIME_ENVS = frozenset({"staging", "development", "test", "local"})


def full_studio_enabled() -> bool:
    """LEAF_STUDIO_FULL_ENABLED: '1' or 'true' is on, any other set value is off.

    Unset is on only where LEAF_RUNTIME_ENV is staging, development, test or local
    (the platform/api.py allowlist) and off everywhere else, including production
    and an unset LEAF_RUNTIME_ENV (fails closed; waitlist at launch). Read per call.
    """
    raw = os.environ.get("LEAF_STUDIO_FULL_ENABLED")
    if raw is not None:
        return raw.strip().lower() in ("1", "true")
    return os.environ.get("LEAF_RUNTIME_ENV", "").strip().lower() in _OPEN_RUNTIME_ENVS


def _require_enabled() -> None:
    # Runs before identity verification, so a closed gate never touches the database.
    if not full_studio_enabled():
        raise HTTPException(404, "Not Found")


def _actor(request: Request, authorization: str | None = Header(default=None),
           _enabled: None = Depends(_require_enabled)) -> Actor:
    # Unlike project APIs, this grant cannot accept a dev/test header identity.
    if not deps.auth_live() or not authorization or "x-guest-session" in request.headers:
        raise HTTPException(401, "Sign in to use Full Studio")
    deps._check_demo(None, authorization, request, deny=True)
    binding = deps._verified_identity(authorization)
    org = binding.platform_tenant_id
    # Scope grants to the platform user, including when their binding rotates.
    digest = sha256(f"studio-full:v1:{org}:{binding.platform_user_id}".encode()).hexdigest()
    return Actor(org, binding.binding_id, digest)


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/studio/full", tags=["studio"],
                   dependencies=[Depends(_require_enabled), Depends(_private)])


class Activation(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Event(Activation):
    event: Literal["shown", "preview", "dismissed", "irrelevant", "entered",
                   "advanced_action", "task_complete", "returned", "plans", "retained"]
    reason: Literal["interfaces", "workflow", "source", "debug", "versions",
                    "integration", "team", "manual"]
    request_id: UUID


class Access(BaseModel):
    status: Literal["eligible", "trial", "expired", "paid", "unavailable"]
    expires_at: datetime | None
    dismissed_until: datetime | None


_DURATION = timedelta(days=14)
# Bounds studio_full_events growth per subject per UTC day.
_EVENTS_PER_DAY = 100


def _access(cur, actor: Actor, *, activate: bool = False) -> Access:
    # The grant row is created once. Serializing opt-ins on that row also
    # protects the first click when a dismissal arrives in another tab.
    _active_workspace(cur, actor)
    if activate:
        _ensure_row(cur, actor)
    row = cur.execute(
        "SELECT started_at, dismissed_until, paid_count_at_start, conversion_observed_at "
        "FROM studio_full_access WHERE subject_digest=%s AND org_id=%s"
        + (" FOR UPDATE" if activate else ""),
        (actor.subject_digest, actor.org_id),
    ).fetchone() or {}
    account = cur.execute(
        "SELECT status, plan, subscription_paid_count, statement_timestamp() AS observed_at "
        "FROM (SELECT %s::uuid AS org_id) AS caller "
        "LEFT JOIN studio_accounts USING (org_id)", (actor.org_id,),
    ).fetchone()
    now = account["observed_at"]
    started = row.get("started_at")
    dismissed = row.get("dismissed_until")
    if dismissed and dismissed <= now:
        dismissed = None
    if account["status"] == "active" and account["plan"] in ("studio_byok", "studio_usage"):
        # Observed workspace conversion following this user's activation. An
        # upgrade click or a client event cannot manufacture an invoice.
        if (started and row["conversion_observed_at"] is None
                and account["subscription_paid_count"] > row["paid_count_at_start"]):
            cur.execute(
                "UPDATE studio_full_access SET conversion_observed_at=%s "
                "WHERE subject_digest=%s AND org_id=%s AND conversion_observed_at IS NULL",
                (now, actor.subject_digest, actor.org_id),
            )
        return Access(status="paid", expires_at=None, dismissed_until=dismissed)
    if account["status"] not in (None, "inactive", "canceled"):
        return Access(status="unavailable", expires_at=None, dismissed_until=dismissed)
    if not started and activate:
        cur.execute(
            "UPDATE studio_full_access SET started_at=%s, paid_count_at_start=%s "
            "WHERE subject_digest=%s AND org_id=%s AND started_at IS NULL",
            (now, account["subscription_paid_count"] or 0, actor.subject_digest, actor.org_id),
        )
        started = now
    expires = started + _DURATION if started else None
    return Access(status="eligible" if not expires else "expired" if now >= expires else "trial",
                  expires_at=expires, dismissed_until=dismissed)


def _active_workspace(cur, actor: Actor) -> None:
    # A request verified just before offboarding cannot re-create purged state.
    if not cur.execute(
        "SELECT 1 FROM orgs WHERE org_id=%s AND status='active' FOR SHARE", (actor.org_id,),
    ).fetchone():
        raise HTTPException(403, "Active workspace required")


def _ensure_row(cur, actor: Actor) -> None:
    cur.execute(
        "INSERT INTO studio_full_access(subject_digest,org_id) VALUES (%s,%s) "
        "ON CONFLICT (subject_digest) DO NOTHING", (actor.subject_digest, actor.org_id),
    )


@router.get("/access")
def access(actor: Actor = Depends(_actor)) -> Access:
    with db.cursor() as cur:
        return _access(cur, actor)


@router.post("/activate")
def activate(body: Activation, actor: Actor = Depends(_actor)) -> Access:
    with db.cursor() as cur:
        return _access(cur, actor, activate=True)


def require_full_studio(actor: Actor = Depends(_actor)) -> Actor:
    """Additional gate only. Callers must still enforce project roles and provider limits."""
    _require_enabled()
    if access(actor).status not in ("paid", "trial"):
        raise HTTPException(403, "Full Studio access required")
    return actor


@router.post("/events")
def record_event(body: Event, actor: Actor = Depends(_actor)) -> dict[str, bool]:
    digest = sha256(f"{actor.subject_digest}:{body.request_id}".encode()).hexdigest()
    with db.cursor() as cur:
        _active_workspace(cur, actor)
        _ensure_row(cur, actor)
        # Serialize concurrent posts for one subject on its grant row.
        cur.execute(
            "SELECT 1 FROM studio_full_access WHERE subject_digest=%s AND org_id=%s FOR UPDATE",
            (actor.subject_digest, actor.org_id),
        )
        today = cur.execute(
            "SELECT count(*) AS n FROM studio_full_events WHERE subject_digest=%s "
            "AND occurred_at >= date_trunc('day', statement_timestamp() AT TIME ZONE 'UTC') "
            "AT TIME ZONE 'UTC'",
            (actor.subject_digest,),
        ).fetchone()["n"]
        if today >= _EVENTS_PER_DAY and not cur.execute(
            "SELECT 1 FROM studio_full_events WHERE subject_digest=%s AND request_digest=%s",
            (actor.subject_digest, digest),
        ).fetchone():
            raise HTTPException(429, "Too many Full Studio events")
        saved = cur.execute(
            "INSERT INTO studio_full_events(subject_digest,request_digest,event,reason) "
            "VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING occurred_at",
            (actor.subject_digest, digest, body.event, body.reason),
        ).fetchone()
        if saved and body.event in ("dismissed", "irrelevant"):
            cur.execute(
                "UPDATE studio_full_access SET dismissed_until=GREATEST(dismissed_until,%s) "
                "WHERE subject_digest=%s AND org_id=%s",
                (saved["occurred_at"] + _DURATION, actor.subject_digest, actor.org_id),
            )
    return {"accepted": True}
