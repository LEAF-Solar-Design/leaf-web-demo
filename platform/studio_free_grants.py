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
- :func:`settle_grant_turn` settles with :func:`settle_amount`. The full-hold
  case passes ``usage_usd=None``, which ``studio_credits.settle`` charges as
  the ledger's own locked hold amount for a free-grant principal (never zero),
  so a caller can never under-report the hold and the stale-hold sweeper
  charges the same.

Daily-cap waitlist (S4, migration 0142; operator 2026-12-14: past the daily
cap, pause new signups and waitlist them until the cap refreshes or grows):

- :func:`admit_or_queue` replaces the bare :func:`ensure_free_grant` call. An
  org whose grant account exists is always ``granted``; a new org is granted
  only when nobody queued ahead of it and today's ``free_grant_day`` headroom
  covers one ``GRANT_USD``, else it is queued (``waitlisted``).
- :func:`admit_waitlisted` (the app's sweep) admits queued orgs FIFO while the
  headroom covers one grant each, under one advisory lock.
- The first waitlisting or daily-cap refusal of a UTC day writes one
  ``studio_free_grant_cap_days`` row and returns a notice the app alarms once.
- :func:`pending_admission_emails` and :func:`mark_emailed` are S5's hooks.

Key rotation: identities are HMACs under ``studio_byok.fingerprint_hmac_key()``
and every claim records the key's ``key_id``. The fingerprint key MUST NOT
rotate without first migrating the claims to the new key: while any claim
carries another ``key_id``, :func:`ensure_free_grant` fails closed and grants
0 to every new org, so a rotation can never reopen a spent identity's grant.
"""
from __future__ import annotations

import hashlib
import hmac
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from typing import Any, Dict, List, Optional, Tuple, Union

from psycopg.rows import dict_row

from . import studio_byok, studio_credits

GRANT_USD = Decimal("1.000000")
PRINCIPAL_PREFIX = studio_credits.FREE_GRANT_PRINCIPAL_PREFIX
DAILY_CAP_KEY = "free_grant_day"
PAYER = "leaf_usage"
MAX_SUBJECT_CHARS = 256
_IDENTITY_DOMAIN = "studio-free-grant:v1:auth0:"
_KEY_ID_DOMAIN = b"studio-free-grant:key-id:v1"
_KEY_ID_HEX = 16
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


def _subject(subject: Any) -> str:
    if not isinstance(subject, str) or not 1 <= len(subject) <= MAX_SUBJECT_CHARS:
        raise ValueError(f"subject must be a string of 1 to {MAX_SUBJECT_CHARS} characters")
    return subject


def _identity_with_key(subject: str, key: bytes) -> str:
    message = f"{_IDENTITY_DOMAIN}{subject}".encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def _key_id_with_key(key: bytes) -> str:
    return hmac.new(key, _KEY_ID_DOMAIN, hashlib.sha256).hexdigest()[:_KEY_ID_HEX]


def identity_hmac(subject: str) -> str:
    """Lowercase hex HMAC-SHA256 of the Auth0 subject; the subject is never kept.

    Fails closed: a non-string, empty or over-long subject raises ``ValueError``
    and an unreadable HMAC key raises ``studio_byok.ByokUnavailableError``.
    """
    subject = _subject(subject)
    return _identity_with_key(subject, bytes(studio_byok.fingerprint_hmac_key()))


def key_id() -> str:
    """16 lowercase hex naming the current fingerprint HMAC key (never the key)."""
    return _key_id_with_key(bytes(studio_byok.fingerprint_hmac_key()))


def _identity_and_key_id(subject: str) -> Tuple[str, str]:
    """Validate the subject first, then fetch the key once for both values."""
    subject = _subject(subject)
    key = bytes(studio_byok.fingerprint_hmac_key())
    return _identity_with_key(subject, key), _key_id_with_key(key)


def _positive_decimal(value: Any, field: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValueError(f"{field} must be a positive Decimal")
    return value


def _metered_cost(cost_usd: Any) -> Optional[Decimal]:
    """A finite, non-negative ledger-sized cost as a Decimal, else ``None``.

    Never raises: any conversion error reads as an invalid cost (full hold).
    """
    if isinstance(cost_usd, bool):
        return None
    try:
        if isinstance(cost_usd, Decimal):
            cost = cost_usd
        elif isinstance(cost_usd, int):
            cost = Decimal(cost_usd)
        elif isinstance(cost_usd, float):
            # repr() of a plain float keeps the shortest exact decimal
            # (0.1 -> "0.1"), so binary float noise can never round an extra
            # micro-dollar up; float() first so a subclass repr cannot interfere.
            cost = Decimal(repr(float(cost_usd)))
        else:
            return None
        if not cost.is_finite() or cost < 0 or cost > studio_credits.MAX_USD:
            return None
        return abs(cost.quantize(studio_credits.MICRO_USD, rounding=ROUND_CEILING))
    except Exception:  # noqa: BLE001 - fail closed to the full hold, never raise
        return None


def settle_amount(outcome: Any, cost_usd: Any) -> Optional[Decimal]:
    """The money rule for one free-grant turn.

    - ``"metered"`` with a finite cost >= 0: the cost rounded UP to the
      micro-dollar (it may exceed the hold; the ledger charges overshoot).
    - ``"no_model"``: zero (a confirmed pre-model refusal or provider 5xx).
    - ``"unknown"``, any other outcome, or ``"metered"`` with a missing,
      negative, NaN, infinite or non-numeric cost: ``None``, meaning the full
      hold, which ``studio_credits.settle`` reads from the locked hold row
      (a free-grant hold is never charged zero for ``None``).
    """
    if outcome == "metered":
        return _metered_cost(cost_usd)
    if outcome == "no_model":
        return Decimal("0")
    return None


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
def ensure_free_grant(
    conn: Any, org_id: Any, subject: str, *,
    max_attempts: int = studio_credits.DEFAULT_MAX_ATTEMPTS,
) -> Decimal:
    """Create the org's grant account once; return its granted amount.

    One SERIALIZABLE transaction: an existing grant account wins; otherwise,
    when every stored claim carries the current ``key_id``, the identity's
    claim is inserted (``ON CONFLICT DO NOTHING``) and read back, and the
    account is created with ``GRANT_USD`` only when that claim belongs to this
    org, else with 0 (the identity already spent its grant elsewhere, or
    another identity claimed this org first). A claim under another key fails
    closed: the account is created with 0 and no claim is written. Idempotent
    under retries and concurrent calls: every decision input is re-read on a
    serialization or unique-violation retry.
    """
    org = _org_uuid(org_id)
    identity, current_key = _identity_and_key_id(subject)
    attempts = studio_credits._attempts(max_attempts)

    def operation(c: Any) -> Decimal:
        with c.cursor(row_factory=dict_row) as cur:
            return _grant_in_tx(cur, org, identity, current_key)

    return studio_credits._serializable(conn, operation, max_attempts=attempts,
                                        retry_unique=True)


def _grant_in_tx(cur: Any, org: uuid.UUID, identity: str, current_key: str) -> Decimal:
    """The body of :func:`ensure_free_grant`, inside the caller's SERIALIZABLE
    transaction (``cur`` is a ``dict_row`` cursor). Returns the granted amount."""
    grant = principal(org)
    account = cur.execute(
        "SELECT granted_usd FROM studio_credit_accounts "
        "WHERE principal_kind = %s AND principal_id = %s",
        (grant.kind, grant.id),
    ).fetchone()
    if account is not None:
        return account["granted_usd"]
    # min/max read the key_id index in O(log n); any other key in the
    # table means the claims were not migrated after a key rotation.
    keys = cur.execute(
        "SELECT min(key_id) AS low, max(key_id) AS high FROM studio_free_grant_claims"
    ).fetchone()
    rotated = keys["low"] is not None and (
        keys["low"] != current_key or keys["high"] != current_key)
    granted = _ZERO
    if not rotated:
        cur.execute(
            "INSERT INTO studio_free_grant_claims "
            "(identity_hmac, org_id, granted_usd, key_id) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (identity, org, GRANT_USD, current_key),
        )
        claim = cur.execute(
            "SELECT org_id FROM studio_free_grant_claims WHERE identity_hmac = %s",
            (identity,),
        ).fetchone()
        if claim is not None and claim["org_id"] == org:
            granted = GRANT_USD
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


def budget_summary(
    conn: Any, org_id: Any, *, max_attempts: int = studio_credits.DEFAULT_MAX_ATTEMPTS,
) -> Dict[str, Any]:
    """``{granted_usd, remaining_usd, exhausted}`` for the org's grant.

    ``remaining = granted - settled - open holds``, never below 0; exhausted
    when remaining is below ``studio_credits.DEFAULT_MIN_USD``. A missing
    account reads granted 0, remaining 0, exhausted.

    A missing account whose org is on the daily-cap waitlist (un-admitted)
    also carries ``waitlist: {position, queued_at, admits_at}``.

    ``exhausted`` is computed NET OF OPEN HOLDS: while a turn's hold is open
    the grant can read exhausted and recover when the turn settles below its
    hold. Callers must not send a user to connect their own key while a hold
    is open; decide after the turn settles.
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
                missing: Dict[str, Any] = {
                    "granted_usd": _ZERO, "remaining_usd": _ZERO, "exhausted": True}
                waiting = _waitlist_entry(cur, _org_uuid(org_id))
                if waiting is not None:
                    missing["waitlist"] = waiting
                return missing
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
    conn: Any, hold_id: Any, *, outcome: str, cost_usd: Any,
    max_attempts: int = studio_credits.DEFAULT_MAX_ATTEMPTS,
) -> studio_credits.Settlement:
    """Settle one grant hold by :func:`settle_amount`.

    The hold amount is never taken from the caller: the full-hold case passes
    ``usage_usd=None`` and the ledger charges its own locked hold amount (a
    free-grant principal is never charged zero for ``None``). Only pass hold
    ids returned by :func:`reserve_grant_turn`.
    """
    return studio_credits.settle(conn, hold_id, usage_usd=settle_amount(outcome, cost_usd),
                                 max_attempts=max_attempts)


# --------------------------------------------------------------------------- #
# Daily-cap waitlist (0142)
# --------------------------------------------------------------------------- #
WAITLIST_TABLE = "studio_free_grant_waitlist"
CAP_DAYS_TABLE = "studio_free_grant_cap_days"
MAX_WAITLIST_BATCH = 1000
# One sweep at a time across app instances (transaction-scoped advisory lock).
_SWEEP_LOCK_NAME = "studio_free_grants.admit_waitlisted"


@dataclass(frozen=True)
class Admission:
    """The outcome of :func:`admit_or_queue`.

    ``state`` is ``"granted"`` (``granted_usd`` is the account's grant, 0 when
    the identity already spent its grant elsewhere) or ``"waitlisted"``
    (``position`` is the 1-based FIFO rank, ``admits_at`` the next 00:00 UTC
    reset). ``headroom_usd`` and ``resets_at`` describe today's
    ``free_grant_day`` cap for every state. ``notice`` is set only on the
    first cap-reached event of the UTC day: ``{day, spent_usd,
    waitlist_count}`` for the caller to alarm once.
    """

    state: str
    granted_usd: Decimal
    headroom_usd: Decimal
    resets_at: datetime
    position: Optional[int] = None
    queued_at: Optional[datetime] = None
    admits_at: Optional[datetime] = None
    notice: Optional[Dict[str, Any]] = None


def _batch_limit(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_WAITLIST_BATCH:
        raise ValueError(f"limit must be an integer from 1 to {MAX_WAITLIST_BATCH}")
    return value


def _today(cur: Any) -> Tuple[str, datetime, Decimal]:
    """``(day, resets_at, spent_usd)`` for the ``free_grant_day`` cap.

    ``day`` is the UTC day ``studio_credits.reserve`` keys its counters by,
    ``resets_at`` the next 00:00 UTC, and ``spent_usd`` today's counter
    (settled plus held, exactly as ``reserve`` counts it)."""
    row = cur.execute(
        "SELECT to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS day, "
        "(date_trunc('day', now() AT TIME ZONE 'UTC') + interval '1 day') "
        "AT TIME ZONE 'UTC' AS resets_at"
    ).fetchone()
    counter = cur.execute(
        f"SELECT value FROM {studio_credits.COUNTER_TABLE} "
        "WHERE namespace = %s AND counter_key = %s",
        (studio_credits.COUNTER_NAMESPACE, f"{row['day']}:{DAILY_CAP_KEY}"),
    ).fetchone()
    micro = 0 if counter is None else int(counter["value"])
    spent = Decimal(max(micro, 0)).scaleb(-6).quantize(studio_credits.MICRO_USD)
    return row["day"], row["resets_at"], spent


def _headroom(daily_cap: Decimal, spent: Decimal) -> Decimal:
    headroom = (daily_cap - spent).quantize(studio_credits.MICRO_USD)
    return headroom if headroom > 0 else _ZERO


def _waitlist_count(cur: Any) -> int:
    return int(cur.execute(
        f"SELECT count(*) AS n FROM {WAITLIST_TABLE} WHERE admitted_at IS NULL"
    ).fetchone()["n"])


def _position(cur: Any, org: uuid.UUID, queued_at: datetime) -> int:
    return int(cur.execute(
        f"SELECT count(*) AS n FROM {WAITLIST_TABLE} "
        "WHERE admitted_at IS NULL AND (queued_at, org_id) <= (%s, %s)",
        (queued_at, org),
    ).fetchone()["n"])


def _waitlist_entry(cur: Any, org: uuid.UUID) -> Optional[Dict[str, Any]]:
    """``{position, queued_at, admits_at}`` for an un-admitted org, else None."""
    own = cur.execute(
        f"SELECT queued_at FROM {WAITLIST_TABLE} WHERE org_id = %s AND admitted_at IS NULL",
        (org,),
    ).fetchone()
    if own is None:
        return None
    _, resets_at, _ = _today(cur)
    return {"position": _position(cur, org, own["queued_at"]),
            "queued_at": own["queued_at"], "admits_at": resets_at}


def _note_cap_day(cur: Any, day: str, spent: Decimal) -> Optional[Dict[str, Any]]:
    """Insert today's cap-reached row; the notice only when this call inserted it."""
    inserted = cur.execute(
        f"INSERT INTO {CAP_DAYS_TABLE} (day) VALUES (%s) ON CONFLICT (day) DO NOTHING "
        "RETURNING day",
        (day,),
    ).fetchone()
    if inserted is None:
        return None
    return {"day": day, "spent_usd": spent, "waitlist_count": _waitlist_count(cur)}


def admit_or_queue(
    conn: Any, org_id: Any, subject: str, *, daily_cap_usd: Decimal,
    max_attempts: int = studio_credits.DEFAULT_MAX_ATTEMPTS,
) -> Admission:
    """Grant the org its free AI grant, or queue it for the next cap reset.

    One SERIALIZABLE transaction. An existing grant account is ``granted``
    with no queue check (started accounts keep their balance). Otherwise the
    org is granted (:func:`ensure_free_grant` semantics, same claim rules)
    only when no OTHER org's un-admitted row is queued ahead of it and today's
    headroom (``daily_cap_usd`` minus the ``free_grant_day`` counter) is at
    least ``GRANT_USD``; else its waitlist row is inserted (idempotent, the
    original ``queued_at`` kept) and the result is ``waitlisted``. Inputs are
    validated before any database access; exhausting the retry budget
    re-raises (callers answer a retryable 503, never a 402).
    """
    daily = _positive_decimal(daily_cap_usd, "daily_cap_usd")
    org = _org_uuid(org_id)
    identity, current_key = _identity_and_key_id(subject)
    subject_ref = _subject(subject)
    attempts = studio_credits._attempts(max_attempts)
    grant = principal(org)

    def operation(c: Any) -> Admission:
        with c.cursor(row_factory=dict_row) as cur:
            day, resets_at, spent = _today(cur)
            headroom = _headroom(daily, spent)
            account = cur.execute(
                "SELECT granted_usd FROM studio_credit_accounts "
                "WHERE principal_kind = %s AND principal_id = %s",
                (grant.kind, grant.id),
            ).fetchone()
            if account is not None:
                return Admission("granted", account["granted_usd"], headroom, resets_at)
            own = cur.execute(
                f"SELECT queued_at, admitted_at FROM {WAITLIST_TABLE} WHERE org_id = %s",
                (org,),
            ).fetchone()
            if own is not None and own["admitted_at"] is not None:
                # Admitted earlier; the grant account is (re)created idempotently.
                return Admission("granted", _grant_in_tx(cur, org, identity, current_key),
                                 headroom, resets_at)
            if own is None:
                ahead = cur.execute(
                    f"SELECT 1 AS ahead FROM {WAITLIST_TABLE} "
                    "WHERE admitted_at IS NULL AND org_id <> %s LIMIT 1",
                    (org,),
                ).fetchone()
            else:
                ahead = cur.execute(
                    f"SELECT 1 AS ahead FROM {WAITLIST_TABLE} WHERE admitted_at IS NULL "
                    "AND org_id <> %s AND (queued_at, org_id) < (%s, %s) LIMIT 1",
                    (org, own["queued_at"], org),
                ).fetchone()
            if ahead is None and headroom >= GRANT_USD:
                granted = _grant_in_tx(cur, org, identity, current_key)
                if own is not None:
                    cur.execute(
                        f"UPDATE {WAITLIST_TABLE} SET admitted_at = now() "
                        "WHERE org_id = %s AND admitted_at IS NULL",
                        (org,),
                    )
                return Admission("granted", granted, headroom, resets_at)
            if own is None:
                cur.execute(
                    f"INSERT INTO {WAITLIST_TABLE} (org_id, identity_hmac, subject_ref) "
                    "VALUES (%s, %s, %s) ON CONFLICT (org_id) DO NOTHING",
                    (org, identity, subject_ref),
                )
                own = cur.execute(
                    f"SELECT queued_at, admitted_at FROM {WAITLIST_TABLE} WHERE org_id = %s",
                    (org,),
                ).fetchone()
                if own is None:
                    raise studio_credits.LedgerInconsistent(
                        "free grant waitlist row vanished after insert")
            return Admission(
                "waitlisted", _ZERO, headroom, resets_at,
                position=_position(cur, org, own["queued_at"]),
                queued_at=own["queued_at"], admits_at=resets_at,
                notice=_note_cap_day(cur, day, spent))

    return studio_credits._serializable(conn, operation, max_attempts=attempts,
                                        retry_unique=True)


def note_daily_cap_reached(
    conn: Any, *, max_attempts: int = studio_credits.DEFAULT_MAX_ATTEMPTS,
) -> Optional[Dict[str, Any]]:
    """Record that a started account was refused for the daily cap.

    Returns ``{day, spent_usd, waitlist_count}`` only for the first cap-reached
    event of the UTC day (shared with :func:`admit_or_queue`), else None."""
    attempts = studio_credits._attempts(max_attempts)

    def operation(c: Any) -> Optional[Dict[str, Any]]:
        with c.cursor(row_factory=dict_row) as cur:
            day, _, spent = _today(cur)
            return _note_cap_day(cur, day, spent)

    return studio_credits._serializable(conn, operation, max_attempts=attempts,
                                        retry_unique=True)


def admit_waitlisted(
    conn: Any, *, daily_cap_usd: Decimal, limit: int = 50,
    max_attempts: int = studio_credits.DEFAULT_MAX_ATTEMPTS,
) -> int:
    """Admit queued orgs FIFO while today's headroom covers one grant each.

    One SERIALIZABLE transaction under a transaction-scoped advisory lock, so
    two app instances never admit against the same headroom (the loser admits
    0 this tick). Admits at most ``min(limit, floor(headroom / GRANT_USD))``
    rows by ``(queued_at, org_id)``, granting each with its stored subject
    (same claim rules as :func:`ensure_free_grant`) and stamping
    ``admitted_at``. Idempotent: an admitted row is never admitted again.
    Returns the number admitted."""
    daily = _positive_decimal(daily_cap_usd, "daily_cap_usd")
    batch = _batch_limit(limit)
    attempts = studio_credits._attempts(max_attempts)

    def operation(c: Any) -> int:
        with c.cursor(row_factory=dict_row) as cur:
            locked = cur.execute(
                "SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS locked",
                (_SWEEP_LOCK_NAME,),
            ).fetchone()
            if not locked["locked"]:
                return 0
            _, _, spent = _today(cur)
            slots = min(batch, int(_headroom(daily, spent) // GRANT_USD))
            if slots <= 0:
                return 0
            rows = cur.execute(
                f"SELECT org_id, subject_ref FROM {WAITLIST_TABLE} WHERE admitted_at IS NULL "
                "ORDER BY queued_at, org_id LIMIT %s FOR UPDATE",
                (slots,),
            ).fetchall()
            if not rows:
                return 0
            key = bytes(studio_byok.fingerprint_hmac_key())
            current_key = _key_id_with_key(key)
            admitted = 0
            for row in rows:
                identity = _identity_with_key(_subject(row["subject_ref"]), key)
                _grant_in_tx(cur, _org_uuid(row["org_id"]), identity, current_key)
                updated = cur.execute(
                    f"UPDATE {WAITLIST_TABLE} SET admitted_at = now() "
                    "WHERE org_id = %s AND admitted_at IS NULL",
                    (row["org_id"],),
                )
                admitted += updated.rowcount
            return admitted

    return studio_credits._serializable(conn, operation, max_attempts=attempts,
                                        retry_unique=True)


def email_settings(conn: Any) -> Dict[str, Any]:
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            "SELECT admission_emails_paused, updated_at FROM studio_free_grant_email_settings "
            "WHERE id"
        ).fetchone() or {"admission_emails_paused": True, "updated_at": None}


def set_admission_emails_paused(conn: Any, paused: bool) -> None:
    if not isinstance(paused, bool):
        raise ValueError("paused must be a boolean")
    with conn.transaction():
        conn.execute(
            "INSERT INTO studio_free_grant_email_settings (admission_emails_paused) VALUES (%s) "
            "ON CONFLICT (id) DO UPDATE SET admission_emails_paused = EXCLUDED.admission_emails_paused, "
            "updated_at = now()", (paused,),
        )


_NEW_EMAIL_DAY = "(email_attempted_at AT TIME ZONE 'UTC')::date < (now() AT TIME ZONE 'UTC')::date"
_EMAIL_DUE = (
    "admitted_at IS NOT NULL AND emailed_at IS NULL "
    "AND email_status IS DISTINCT FROM 'no_address' "
    "AND (email_status IS DISTINCT FROM 'sending' OR email_attempted_at < now() - interval '5 minutes') "
    f"AND (email_attempts < 3 OR {_NEW_EMAIL_DAY})"
)


def claim_admission_email(conn: Any, org_id: Any) -> Optional[Dict[str, Any]]:
    """Commit one attempt before network I/O. Only the winning worker gets a row."""
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            f"UPDATE {WAITLIST_TABLE} AS w SET email_status = 'sending', "
            f"email_attempts = CASE WHEN {_NEW_EMAIL_DAY} THEN 1 ELSE email_attempts + 1 END, "
            "email_attempted_at = now(), email_http_status = NULL "
            f"WHERE org_id = %s AND {_EMAIL_DUE} AND EXISTS ("
            "SELECT 1 FROM studio_free_grant_email_settings WHERE id AND NOT admission_emails_paused) "
            # Like project_lifecycle, support bindings predating the optional email field.
            "RETURNING email_attempted_at, (SELECT NULLIF(btrim(to_jsonb(b)->>'email'), '') "
            "FROM identity_bindings b WHERE b.platform_tenant_id = w.org_id "
            "AND b.external_authority = 'auth0' AND b.external_subject = w.subject_ref "
            "AND b.status = 'active') AS email",
            (_org_uuid(org_id),),
        ).fetchone()


def record_admission_email_failure(
    conn: Any, org_id: Any, attempted_at: datetime, *, no_address: bool = False,
    http_status: Optional[int] = None,
) -> None:
    with conn.transaction():
        conn.execute(
            f"UPDATE {WAITLIST_TABLE} SET email_status = %s, email_http_status = %s "
            "WHERE org_id = %s AND email_attempted_at = %s AND email_status = 'sending'",
            ("no_address" if no_address else "failed", http_status, _org_uuid(org_id), attempted_at),
        )


def pending_admission_emails(
    conn: Any, limit: int = 50, *, max_attempts: int = studio_credits.DEFAULT_MAX_ATTEMPTS,
) -> List[Dict[str, Any]]:
    """Admitted rows not yet emailed, oldest admission first (S5 sends them).

    Each item is ``{org_id, subject_ref, admitted_at}``. ``subject_ref`` is for
    the sender's address lookup only: never log it or return it from an API."""
    batch = _batch_limit(limit)
    attempts = studio_credits._attempts(max_attempts)

    def operation(c: Any) -> List[Dict[str, Any]]:
        with c.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(
                f"SELECT org_id, subject_ref, admitted_at FROM {WAITLIST_TABLE} "
                f"WHERE {_EMAIL_DUE} "
                "ORDER BY admitted_at, org_id LIMIT %s",
                (batch,),
            ).fetchall()
        return [dict(row) for row in rows]

    return studio_credits._serializable(conn, operation, max_attempts=attempts)


def mark_emailed(
    conn: Any, org_id: Any, *, max_attempts: int = studio_credits.DEFAULT_MAX_ATTEMPTS,
) -> bool:
    """Stamp ``emailed_at`` on an admitted row once; True when this call did."""
    org = _org_uuid(org_id)
    attempts = studio_credits._attempts(max_attempts)

    def operation(c: Any) -> bool:
        with c.cursor() as cur:
            updated = cur.execute(
                f"UPDATE {WAITLIST_TABLE} SET emailed_at = now(), email_status = 'sent' "
                "WHERE org_id = %s "
                "AND admitted_at IS NOT NULL AND emailed_at IS NULL",
                (org,),
            )
            return updated.rowcount == 1

    return studio_credits._serializable(conn, operation, max_attempts=attempts)
