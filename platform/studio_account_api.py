"""Self-service deletion scoped to a verified platform tenant and user."""

import os
from hashlib import sha256
from typing import NamedTuple
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from . import db, deps, offboard, project_lifecycle, store
from .models import IdentityBinding
from .studio_full import _private


def _require_enabled() -> None:
    if os.environ.get("STUDIO_ACCOUNT_DELETION", "0").strip().lower() not in ("1", "true"):
        raise HTTPException(404, "Not Found")


router = APIRouter(prefix="/studio/account", tags=["studio"],
                   dependencies=[Depends(_require_enabled), Depends(_private)])


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm_email: str


class Actor(NamedTuple):
    binding: IdentityBinding
    claims: dict
    session_id: UUID | None

    @property
    def scope(self):
        return self.binding.platform_tenant_id, self.binding.platform_user_id


def _actor(request: Request, authorization: str | None = Header(default=None),
           _enabled: None = Depends(_require_enabled)) -> Actor:
    if not deps.auth_live() or not authorization or "x-guest-session" in request.headers:
        raise HTTPException(401, "Sign in to manage your account")
    deps._check_demo(None, authorization, request, deny=True)
    # Same lookup as deps._verified_identity, retaining the signed email claims.
    claims = deps._server_auth().verify_platform_token(authorization)
    subject = claims.get("sub")
    binding = store.resolve_active_identity_binding("auth0", subject) if subject else None
    if binding is None:
        raise HTTPException(403, "No active platform identity")
    session = getattr(request.state, "service_browser_session", None)
    current = session["binding_id"] if session and session["subject"] == subject else None
    return Actor(binding, claims, current)


def _confirmed_email(actor: Actor, request: Request, supplied: str) -> str:
    profile = actor.claims
    # Access tokens can omit profile claims. Only use the configured issuer
    # and require UserInfo to identify the same verified subject.
    if "email" not in profile:
        import requests

        issuer = deps._server_auth().issuer()
        if not issuer.startswith("https://") or profile.get("iss") != issuer:
            raise HTTPException(422, "Verified email required")
        try:
            response = requests.get(issuer.rstrip("/") + "/userinfo",
                                    headers={"Authorization": request.headers["authorization"]},
                                    timeout=3, allow_redirects=False)
            profile = response.json() if response.status_code == 200 else {}
        except (requests.RequestException, ValueError):
            raise HTTPException(503, "Email verification unavailable") from None
    if (not isinstance(profile, dict) or profile.get("sub") != actor.binding.external_subject
            or profile.get("email_verified") is not True or not supplied.strip()
            or not isinstance(profile.get("email"), str)
            or profile["email"].casefold() != supplied.casefold()):
        raise HTTPException(422, "Confirm your verified email")
    return supplied.casefold()


def _lock_active_org(cur, org_id):
    cur.execute("SELECT status FROM orgs WHERE org_id = %s FOR UPDATE", (org_id,))
    org = cur.fetchone()
    return org and org["status"] == "active"


def _members(cur, org_id):
    cur.execute("SELECT binding_id, platform_user_id, role, external_subject "
                "FROM identity_bindings "
                "WHERE platform_tenant_id = %s AND status = 'active' FOR UPDATE", (org_id,))
    return cur.fetchall()


def _owners(members):
    return {m["platform_user_id"] for m in members if m["role"] == "owner"}


def _billing_blocker(cur, org):
    """Why the org's purge must wait for billing to settle, else None.

    Locks the studio_accounts row so a checkout reservation or webhook cannot
    interleave with the decision. Settled windows ('paid', 'forgiven') pass;
    their ledger rows are retained by offboard_org.
    """
    cur.execute("SELECT status, checkout_attempt, checkout_subscription, checkout_unresolved "
                "FROM studio_accounts WHERE org_id = %s FOR UPDATE", (org,))
    account = cur.fetchone()
    if account and account["status"] == "past_due":
        return "past_due"
    if account and (account["checkout_attempt"] or account["checkout_subscription"]
                    or account["checkout_unresolved"] > 0):
        return "checkout_pending"
    cur.execute("SELECT 1 FROM studio_usage_invoices WHERE org_id = %s "
                "AND status IN ('pending', 'failed') LIMIT 1", (org,))
    if cur.fetchone():
        return "usage_invoice_unsettled"
    principal = str(org)
    cur.execute("SELECT 1 FROM studio_credit_holds WHERE principal_kind = 'org' "
                "AND principal_id = %s AND payer = 'leaf_usage' AND settled_at IS NULL "
                "LIMIT 1", (principal,))
    if cur.fetchone():
        return "usage_hold_open"
    cur.execute("SELECT 1 FROM studio_usage_events WHERE principal_kind = 'org' "
                "AND principal_id = %s AND payer = 'leaf_usage' AND usd > 0 "
                "AND invoiced_window_id IS NULL LIMIT 1", (principal,))
    if cur.fetchone():
        return "usage_unbilled"
    return None


def _user_subjects(cur, org, user):
    """Every subject the user ever bound in this org, unless another org now
    binds it actively (an active subject is unique across orgs)."""
    cur.execute("SELECT DISTINCT b.external_subject FROM identity_bindings b "
                "WHERE b.platform_tenant_id = %s AND b.platform_user_id = %s "
                "AND NOT EXISTS (SELECT 1 FROM identity_bindings o "
                "WHERE o.external_subject = b.external_subject AND o.status = 'active' "
                "AND o.platform_tenant_id <> b.platform_tenant_id)", (org, user))
    return [row["external_subject"] for row in cur.fetchall()]


def _revoke_sign_ins(cur, subjects, keep=None):
    """Revoke browser sessions (except ``keep``) and expire unconsumed logins."""
    cur.execute("UPDATE service_browser_sessions SET revoked_at = clock_timestamp() "
                "WHERE subject = ANY(%s) AND binding_id IS DISTINCT FROM %s "
                "AND revoked_at IS NULL", (subjects, keep))
    cur.execute("UPDATE service_login_challenges SET expires_at = clock_timestamp() "
                "WHERE subject = ANY(%s) AND consumed_at IS NULL "
                "AND expires_at > clock_timestamp()", (subjects,))


@router.post("/deletion")
def schedule(body: Confirmation, request: Request, actor: Actor = Depends(_actor),
             idempotency_key: str = Header(default=..., alias="Idempotency-Key")):
    try:
        key = project_lifecycle._validate_idempotency_key(idempotency_key)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    email = _confirmed_email(actor, request, body.confirm_email)
    org, user = actor.scope
    key_digest = sha256(key.encode()).hexdigest()
    digest = sha256(f"deletion:v1:{org}:{user}:{email}".encode()).hexdigest()
    with db.cursor() as cur:
        # The org lock serializes receipt creation and membership changes.
        if not _lock_active_org(cur, org):
            raise HTTPException(404, "Not Found")
        members = _members(cur, org)
        own = next((m for m in members if m["binding_id"] == actor.binding.binding_id
                    and m["platform_user_id"] == user), None)
        if not own:
            raise HTTPException(403, "No active platform identity")
        cur.execute("SELECT key_digest, input_digest, status, purge_after "
                    "FROM studio_account_deletions WHERE org_id = %s AND user_id = %s "
                    "AND (key_digest = %s OR status IN ('scheduled', 'purging')) FOR UPDATE",
                    (org, user, key_digest))
        for row in cur.fetchall():
            if (row["key_digest"] != key_digest or row["input_digest"] != digest
                    or row["status"] != "scheduled"):
                raise HTTPException(409, "Deletion already requested or key already used")
            return {"status": "scheduled", "purge_after": row["purge_after"]}

        shared = any(m["platform_user_id"] != user for m in members)
        if shared and _owners(members) == {user}:
            raise HTTPException(409, "Transfer ownership before deleting your account")
        purge_org = not shared and own["role"] == "owner"
        if purge_org and _billing_blocker(cur, org):
            raise HTTPException(409, "Settle open billing before deleting your account")
        cur.execute("INSERT INTO studio_account_deletions "
                    "(org_id, user_id, key_digest, input_digest, purge_org) "
                    "VALUES (%s, %s, %s, %s, %s) RETURNING status, purge_after",
                    (org, user, key_digest, digest, purge_org))
        result = cur.fetchone()
        subjects = [m["external_subject"] for m in members if m["platform_user_id"] == user]
        _revoke_sign_ins(cur, subjects, keep=actor.session_id)
        cur.execute("UPDATE link_devices SET revoked_at = clock_timestamp() "
                    "WHERE tenant_id = %s AND owner_subject = ANY(%s) AND revoked_at IS NULL",
                    (str(org), subjects))
        if purge_org:
            # The vault helpers require idle connections. Keep both physical
            # deletes atomic with the receipt and session revocation instead.
            cur.execute("DELETE FROM studio_byok_keys WHERE org_id = %s", (org,))
            cur.execute("DELETE FROM studio_openrouter_keys WHERE org_id = %s", (org,))
        return result


@router.get("/deletion")
def state(actor: Actor = Depends(_actor)):
    with db.cursor() as cur:
        cur.execute("SELECT status, purge_after FROM studio_account_deletions "
                    "WHERE org_id = %s AND user_id = %s AND status IN ('scheduled', 'purging')",
                    actor.scope)
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Not Found")
        return row


@router.delete("/deletion")
def cancel(actor: Actor = Depends(_actor)):
    with db.cursor() as cur:
        cur.execute("UPDATE studio_account_deletions SET status = 'cancelled' "
                    "WHERE org_id = %s AND user_id = %s AND status = 'scheduled' "
                    "RETURNING status", actor.scope)
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Not Found")
        return row


_RECEIPT = "org_id = %s AND user_id = %s AND key_digest = %s"


def _claim(receipt):
    org, user, _ = receipt
    with db.cursor() as cur:
        if not _lock_active_org(cur, org):
            return False
        cur.execute("SELECT status, purge_org FROM studio_account_deletions WHERE " + _RECEIPT +
                    " AND purge_after <= now() FOR UPDATE SKIP LOCKED", receipt)
        row = cur.fetchone()
        if not row or row["status"] != "scheduled":
            return False
        members = _members(cur, org)
        owners = _owners(members)
        users = {m["platform_user_id"] for m in members}
        if row["purge_org"]:
            # Never expand the original authorization or erase a new member.
            eligible = users == owners == {user}
            if eligible and _billing_blocker(cur, org):
                return False  # Deferred: still scheduled, billing rows untouched.
            status = "purging" if eligible else "cancelled"
        elif user in users and (user not in owners or owners - {user}):
            cur.execute("UPDATE identity_bindings SET status = 'revoked', revoked_at = now() "
                        "WHERE platform_tenant_id = %s AND platform_user_id = %s "
                        "AND status = 'active'", (org, user))
            subjects = _user_subjects(cur, org, user)
            _revoke_sign_ins(cur, subjects)
            devices = ("SELECT device_id FROM link_devices "
                       "WHERE tenant_id = %s AND owner_subject = ANY(%s)")
            cur.execute(f"DELETE FROM link_device_nonces WHERE device_id IN ({devices})",
                        (str(org), subjects))
            cur.execute("DELETE FROM link_devices WHERE tenant_id = %s AND owner_subject = ANY(%s)",
                        (str(org), subjects))
            status = "purged"
        else:
            status = "cancelled"
        cur.execute("UPDATE studio_account_deletions SET status = %s WHERE " + _RECEIPT,
                    (status, *receipt))
        return status == "purged"


def purge_due_deletions(org_id: UUID | None = None) -> int:
    """Process due receipts once per invocation. Partial offboards remain retryable."""
    _require_enabled()
    with db.cursor() as cur:
        cur.execute("SELECT org_id, user_id, key_digest, status FROM studio_account_deletions "
                    "WHERE status IN ('scheduled', 'purging') AND purge_after <= now() "
                    "AND (%s::uuid IS NULL OR org_id = %s)", (org_id, org_id))
        due = cur.fetchall()
    completed = 0
    for row in due:
        receipt = (row["org_id"], row["user_id"], row["key_digest"])
        if row["status"] == "scheduled" and _claim(receipt):
            completed += 1
            continue
        # Lock just the receipt across offboard's independent transactions.
        with db.cursor() as cur:
            cur.execute("SELECT 1 FROM studio_account_deletions WHERE " + _RECEIPT +
                        " AND status = 'purging' AND purge_org FOR UPDATE SKIP LOCKED", receipt)
            if not cur.fetchone():
                continue
            cur.execute("SELECT status FROM orgs WHERE org_id = %s", (row["org_id"],))
            if cur.fetchone()["status"] != "deleted":
                # A partial purge may resume after the owner's access was revoked.
                # Avoid locks on bindings that offboard deletes on another connection.
                cur.execute("SELECT platform_user_id, role FROM identity_bindings "
                            "WHERE platform_tenant_id = %s AND status = 'active'",
                            (row["org_id"],))
                members = cur.fetchall()
                if (_owners(members) != {row["user_id"]}
                        or any(m["platform_user_id"] != row["user_id"] for m in members)):
                    continue
                # Commit the billing check before offboard_org opens its own
                # connections: they update the studio_accounts row it locks.
                with db.cursor() as check:
                    if _billing_blocker(check, row["org_id"]):
                        continue  # Deferred: still purging, billing rows untouched.
                result = offboard.offboard_org(
                    row["org_id"], key_purge_hook=offboard.default_key_purge_hook,
                    blob_purge_hook=offboard.default_blob_purge_hook,
                    stripe_cancel_hook=offboard.default_stripe_cancel_hook)
                if result.status != "deleted":
                    continue
            cur.execute("UPDATE studio_account_deletions SET status = 'purged' WHERE " +
                        _RECEIPT, receipt)
            completed += 1
    return completed
