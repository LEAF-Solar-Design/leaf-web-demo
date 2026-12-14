"""Studio Lite free AI grant: one lifetime USD grant per Auth0 identity.

Money path (operator 2026-12-14). Every new Studio Lite account gets
``GRANT_USD`` of AI through Leaf's OpenRouter key, then must connect its own.
The grant is an ordinary 0125 credits ledger account under the principal
``('org', 'trial:<org_id>')`` with payer ``leaf_usage``; this module adds the
anti-farming claim (``studio_free_grant_claims``, migration 0141) and the
settlement rule. No network calls; no logging of subjects, identities or org ids.

- :func:`ensure_free_grant` creates the grant account at most once per
  identity: a second org for the same Auth0 subject gets an account granted 0,
  so it starts exhausted. Claims survive offboarding (no foreign key), so a
  re-provisioned identity never receives a second grant.
- :func:`reserve_grant_turn` holds ``min(remaining, cap_usd)`` for one turn
  and charges the hold to the global ``free_grant_day`` daily cap.
- :func:`settle_grant_turn` settles with :func:`settle_amount`, which never
  yields ``None``: payer ``leaf_usage`` charges zero for ``usage_usd=None``,
  which would hand out free tokens, so an unknown outcome charges the full hold.
"""
from __future__ import annotations

import hashlib
import hmac
import uuid
from decimal import ROUND_CEILING, Decimal
from typing import Any, Dict, Union

from psycopg.rows import dict_row

from . import studio_byok, studio_credits

GRANT_USD = Decimal("1.000000")
PRINCIPAL_PREFIX = "trial:"
DAILY_CAP_KEY = "free_grant_day"
PAYER = "leaf_usage"
MAX_SUBJECT_CHARS = 256
_IDENTITY_DOMAIN = "studio-free-grant:v1:auth0:"
_ZERO = Decimal("0.000000")


# --------------------------------------------------------------------------- #
# Pure helpers (no database access)
# --------------------------------------------------------------------------- #
def _org_uuid(org_id: Any) -> uuid.UUID:
    if isinstance(org_id, uuid.UUID):
        return org_id
    try:
        return uuid.UUID(str(org_id))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("org_id must be a UUID") from None


def principal(org_id: Any) -> studio_credits.Principal:
    """The grant's ledger principal: ``('org', 'trial:<canonical uuid>')``."""
    return studio_credits.Principal("org", f"{PRINCIPAL_PREFIX}{_org_uuid(org_id)}")


def identity_hmac(subject: str) -> str:
    """Lowercase hex HMAC-SHA256 of the Auth0 subject; the subject is never kept.

    Fails closed: a non-string, empty or over-long subject raises ``ValueError``
    and an unreadable HMAC key raises ``studio_byok.ByokUnavailableError``.
    """
    if not isinstance(subject, str) or not 1 <= len(subject) <= MAX_SUBJECT_CHARS:
        raise ValueError(f"subject must be a string of 1 to {MAX_SUBJECT_CHARS} characters")
    key = studio_byok.fingerprint_hmac_key()
    message = f"{_IDENTITY_DOMAIN}{subject}".encode("utf-8")
    return hmac.new(bytes(key), message, hashlib.sha256).hexdigest()


def _positive_decimal(value: Any, field: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValueError(f"{field} must be a positive Decimal")
    return value


def _metered_cost(cost_usd: Any) -> Union[Decimal, None]:
    """A finite, non-negative ledger-sized cost as a Decimal, else ``None``."""
    if isinstance(cost_usd, bool):
        return None
    if isinstance(cost_usd, Decimal):
        cost = cost_usd
    elif isinstance(cost_usd, int):
        cost = Decimal(cost_usd)
    elif isinstance(cost_usd, float):
        # repr() keeps the shortest exact decimal (0.1 -> "0.1"), so binary
        # float noise can never round an extra micro-dollar up.
        cost = Decimal(repr(cost_usd))
    else:
        return None
    if not cost.is_finite() or cost < 0 or cost > studio_credits.MAX_USD:
        return None
    return cost


def settle_amount(outcome: str, cost_usd: Any, hold_usd: Decimal) -> Decimal:
    """The money rule for one free-grant turn. Never returns ``None``.

    - ``"metered"`` with a finite cost >= 0: the cost rounded UP to the
      micro-dollar (it may exceed the hold; the ledger charges overshoot).
    - ``"no_model"``: zero (a confirmed pre-model refusal or provider 5xx).
    - ``"unknown"``, any other outcome, or ``"metered"`` with a missing,
      negative, NaN, infinite or non-numeric cost: the full hold.
    """
    if not isinstance(hold_usd, Decimal) or not hold_usd.is_finite() or hold_usd < 0:
        raise ValueError("hold_usd must be a finite non-negative Decimal")
    if outcome == "metered":
        cost = _metered_cost(cost_usd)
        if cost is not None:
            return abs(cost.quantize(studio_credits.MICRO_USD, rounding=ROUND_CEILING))
    elif outcome == "no_model":
        return Decimal("0")
    return hold_usd


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
def ensure_free_grant(
    conn: Any, org_id: Any, subject: str, *,
    max_attempts: int = studio_credits.DEFAULT_MAX_ATTEMPTS,
) -> Decimal:
    """Create the org's grant account once; return its granted amount.

    One SERIALIZABLE transaction: an existing grant account wins; otherwise the
    identity's claim is inserted (``ON CONFLICT DO NOTHING``) and read back, and
    the account is created with ``GRANT_USD`` only when that claim belongs to
    this org, else with 0 (the identity already spent its grant elsewhere).
    Idempotent under retries and concurrent calls: every decision input is
    re-read on a serialization or unique-violation retry.
    """
    grant = principal(org_id)
    org = _org_uuid(org_id)
    identity = identity_hmac(subject)
    attempts = studio_credits._attempts(max_attempts)

    def operation(c: Any) -> Decimal:
        with c.cursor(row_factory=dict_row) as cur:
            account = cur.execute(
                "SELECT granted_usd FROM studio_credit_accounts "
                "WHERE principal_kind = %s AND principal_id = %s",
                (grant.kind, grant.id),
            ).fetchone()
            if account is not None:
                return account["granted_usd"]
            cur.execute(
                "INSERT INTO studio_free_grant_claims (identity_hmac, org_id, granted_usd) "
                "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                (identity, org, GRANT_USD),
            )
            claim = cur.execute(
                "SELECT org_id FROM studio_free_grant_claims WHERE identity_hmac = %s",
                (identity,),
            ).fetchone()
            granted = GRANT_USD if claim is not None and claim["org_id"] == org else _ZERO
            cur.execute(
                "INSERT INTO studio_credit_accounts (principal_kind, principal_id, granted_usd) "
                "VALUES (%s, %s, %s) ON CONFLICT (principal_kind, principal_id) DO NOTHING",
                (grant.kind, grant.id, granted),
            )
            row = cur.execute(
                "SELECT granted_usd FROM studio_credit_accounts "
                "WHERE principal_kind = %s AND principal_id = %s",
                (grant.kind, grant.id),
            ).fetchone()
        if row is None:
            raise studio_credits.LedgerInconsistent("free grant account vanished after insert")
        return row["granted_usd"]

    return studio_credits._serializable(conn, operation, max_attempts=attempts,
                                        retry_unique=True)


def budget_summary(
    conn: Any, org_id: Any, *, max_attempts: int = studio_credits.DEFAULT_MAX_ATTEMPTS,
) -> Dict[str, Any]:
    """``{granted_usd, remaining_usd, exhausted}`` for the org's grant.

    ``remaining = granted - settled - open holds``, never below 0; exhausted
    when remaining is below ``studio_credits.DEFAULT_MIN_USD``. A missing
    account reads granted 0, remaining 0, exhausted.
    """
    grant = principal(org_id)
    attempts = studio_credits._attempts(max_attempts)

    def operation(c: Any) -> Dict[str, Any]:
        with c.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                "SELECT a.granted_usd, a.settled_usd, "
                "COALESCE((SELECT SUM(h.amount_usd) FROM studio_credit_holds h "
                "WHERE h.principal_kind = a.principal_kind "
                "AND h.principal_id = a.principal_id AND h.settled_at IS NULL), 0) AS held "
                "FROM studio_credit_accounts a "
                "WHERE a.principal_kind = %s AND a.principal_id = %s",
                (grant.kind, grant.id),
            ).fetchone()
        if row is None:
            return {"granted_usd": _ZERO, "remaining_usd": _ZERO, "exhausted": True}
        remaining = studio_credits._public_remaining(
            row["granted_usd"] - row["settled_usd"] - row["held"])
        return {"granted_usd": row["granted_usd"], "remaining_usd": remaining,
                "exhausted": remaining < studio_credits.DEFAULT_MIN_USD}

    return studio_credits._serializable(conn, operation, max_attempts=attempts)


def reserve_grant_turn(
    conn: Any, org_id: Any, *, turn_ref: str, cap_usd: Decimal, daily_cap_usd: Decimal,
    max_attempts: int = studio_credits.DEFAULT_MAX_ATTEMPTS,
) -> Union[studio_credits.Hold, studio_credits.Refusal]:
    """Hold ``min(remaining, cap_usd)`` of the grant for one turn, or refuse.

    Both caps must be positive Decimals (``ValueError`` before any database
    access). The hold also charges the global ``free_grant_day`` daily cap.
    """
    cap = _positive_decimal(cap_usd, "cap_usd")
    daily = _positive_decimal(daily_cap_usd, "daily_cap_usd")
    return studio_credits.reserve(
        conn, principal(org_id), turn_ref=turn_ref, payer=PAYER, max_hold_usd=cap,
        min_usd=min(cap, studio_credits.DEFAULT_MIN_USD),
        daily_caps=[(DAILY_CAP_KEY, daily)], max_attempts=max_attempts,
    )


def settle_grant_turn(
    conn: Any, hold_id: Any, *, outcome: str, cost_usd: Any, hold_usd: Decimal,
    max_attempts: int = studio_credits.DEFAULT_MAX_ATTEMPTS,
) -> studio_credits.Settlement:
    """Settle one grant hold with :func:`settle_amount`; never ``usage_usd=None``."""
    usage = settle_amount(outcome, cost_usd, hold_usd)
    return studio_credits.settle(conn, hold_id, usage_usd=usage, max_attempts=max_attempts)
