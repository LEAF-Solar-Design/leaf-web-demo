"""Studio credits ledger core: reserve, settle and sweep per-turn holds.

Money path (new Studio P4-S1, decision D9). Every amount is a ``Decimal`` USD
value that fits NUMERIC(12,6); floats, ints and NaN are refused before any
database access. Each mutation runs in its own SERIALIZABLE transaction on the
caller's idle connection and retries only serialization failures and
deadlocks, up to ``DEFAULT_MAX_ATTEMPTS`` (16) times because every guest
reserve contends on the one global ``trial_day`` counter row. Anything
unexpected raises and rolls the whole transaction back, so a failure never
leaves a partial charge. When every attempt fails with ``SerializationFailure``
or ``DeadlockDetected`` the last exception propagates with nothing written;
HTTP callers (P4-S3, P4-S5) map it to a retryable 503.

One turn:

1. :func:`reserve` computes ``remaining = granted - settled - open holds``,
   refuses ``turn_in_progress`` when the principal already has an open hold,
   sets ``amount = remaining`` (or ``min(remaining, max_hold_usd)`` when the
   caller passes ``max_hold_usd``), refuses ``insufficient_credit`` when
   ``remaining`` or ``amount`` is below ``min_usd``, charges ``amount`` to every
   daily cap through :mod:`counters` (refusing ``daily_cap``) and records a
   hold of exactly ``amount``. Guests reserve the remaining trial balance.
   Org usage callers pass ``max_hold_usd=LEAF_TURN_BUDGET_MAX_USD`` to
   reserve at most one turn budget. The grant is cumulative. Org callers
   use ``studio_stripe.sync_usage_grant`` before reserving a turn because
   ``remaining`` already subtracts what was spent and held.
2. :func:`settle` charges the turn's measured usage, releases the unused
   part of the daily caps, marks the hold settled and writes one
   ``studio_usage_events`` row. Repeating settlement returns the original
   result. The caller contract:

   - Measured usage (``turn_usage.total_cost_usd``): pass it as ``usage_usd``.
     Usage above the hold (overshoot) is charged in full and the overshoot is
     added to the hold's daily counters, because the money is already spent.
   - Dispatch failed BEFORE the harness ran (``TurnBusy``,
     ``TurnRejected(..., pre_harness=True)``): pass ``usage_usd=Decimal("0")``.
     That charges nothing, releases the whole hold and every daily cap charge,
     and frees the principal for a new hold. The ``turn_ref`` stays consumed:
     reserving it again is refused ``turn_ref_used``.
   - Post-dispatch outcome unknown, or ``total_cost_usd`` missing: pass
     ``usage_usd=None``. Source ``full_hold`` flags the turn for review.
     Release the entire hold for paid Leaf usage. Other payers, and the
     free AI grant principals ``('org', 'trial:<org_id>')``, retain the
     full charge. The caller alarms.
3. :func:`sweep` applies the same missing-usage rule to stale open holds.
4. A local-model turn (LocalLink ``local_device`` route, DESIGN 3.8 and A1)
   never calls :func:`reserve` or :func:`settle`: it takes no hold, debits no
   credit and charges no daily cap. :func:`record_local_usage` writes its one
   ``studio_local_usage_events`` row at exactly ``Decimal("0")``; repeating it
   for the same ``turn_ref`` writes nothing. A ``turn_ref`` that ever held a
   hosted hold is refused, so a hosted turn can never take the zero-cost path.

Daily caps are stored as integer micro-USD (1 USD = 1000000) in
``studio_credit_counters`` because the shared counter primitive is
integer-valued. The module prefixes each caller cap key with the database's
UTC day. No HTTP routes, Stripe or guest tables live here, and nothing here
logs principals, turn references or cap keys.
"""
from __future__ import annotations

import random
import time
import uuid
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Any, Callable, List, Optional, Sequence, Tuple, TypeVar, Union

from psycopg import pq
from psycopg.errors import DeadlockDetected, SerializationFailure, UniqueViolation
from psycopg.rows import dict_row

from .counters import SharedCounterStore

_T = TypeVar("_T")

MICRO_USD = Decimal("0.000001")
MAX_USD = Decimal("999999.999999")
DEFAULT_MIN_USD = Decimal("0.05")
# Every guest reserve contends on the global trial_day counter row, so the
# retry budget is sized for that hot row, not for per-principal conflicts.
DEFAULT_MAX_ATTEMPTS = 16
PRINCIPAL_KINDS = ("guest", "org")
PAYERS = ("leaf_trial", "leaf_usage", "byok")
DEFAULT_PAYER = {"guest": "leaf_trial", "org": "leaf_usage"}
REFUSAL_REASONS = ("insufficient_credit", "turn_in_progress", "daily_cap", "turn_ref_used")
COUNTER_TABLE = "studio_credit_counters"
COUNTER_NAMESPACE = "studio_daily_usd_micro"
MAX_TEXT = 200
MAX_CAP_KEY = 150
MAX_SWEEP_LIMIT = 1000
# Free AI grant principals are ('org', 'trial:<org_id>') (studio_free_grants.py).
# Org ids are bare UUIDs, so the prefix never matches a paid org principal.
FREE_GRANT_PRINCIPAL_PREFIX = "trial:"

_COUNTERS = SharedCounterStore(COUNTER_TABLE)


class AccountNotFound(LookupError):
    """The principal has no credit account."""


class HoldNotFound(LookupError):
    """No hold exists with the given id."""


class LedgerInconsistent(RuntimeError):
    """Stored ledger rows disagree; the transaction was rolled back."""


@dataclass(frozen=True)
class Principal:
    """Who pays for a turn: a trial guest or an org."""

    kind: str
    id: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or self.kind not in PRINCIPAL_KINDS:
            raise ValueError("principal kind must be guest or org")
        _text(self.id, "principal id", MAX_TEXT)


@dataclass(frozen=True)
class Account:
    principal: Principal
    granted_usd: Decimal
    settled_usd: Decimal


@dataclass(frozen=True)
class Hold:
    hold_id: uuid.UUID
    principal: Principal
    turn_ref: str
    amount_usd: Decimal
    payer: str


@dataclass(frozen=True)
class Refusal:
    reason: str
    remaining_usd: Decimal
    counter_key: Optional[str] = None


@dataclass(frozen=True)
class Settlement:
    hold_id: uuid.UUID
    turn_ref: str
    hold_usd: Decimal
    charged_usd: Decimal
    released_usd: Decimal
    source: str
    payer: str
    replayed: bool


class _Rollback(Exception):
    """Roll back the open transaction, then return ``result`` to the caller."""

    def __init__(self, result: Any):
        super().__init__("studio credits rollback")
        self.result = result


# --------------------------------------------------------------------------- #
# Validation (runs before any database access)
# --------------------------------------------------------------------------- #
def _text(value: Any, field: str, max_len: int) -> str:
    if (not isinstance(value, str) or not 1 <= len(value) <= max_len
            or value != value.strip()
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError(f"{field} must be 1 to {max_len} printable characters")
    return value


def _decimal(value: Any, field: str) -> Decimal:
    if not isinstance(value, Decimal):
        raise ValueError(f"{field} must be a Decimal")
    if not value.is_finite():
        raise ValueError(f"{field} must be finite")
    if value < 0:
        raise ValueError(f"{field} must not be negative")
    if value > MAX_USD:
        raise ValueError(f"{field} must not exceed {MAX_USD}")
    return value


def _exact_usd(value: Any, field: str, *, positive: bool = False) -> Decimal:
    """Return a NUMERIC(12,6) amount, refusing anything that would round."""
    value = _decimal(value, field)
    if positive and value == 0:
        raise ValueError(f"{field} must be positive")
    exact = value.quantize(MICRO_USD)
    if exact != value:
        raise ValueError(f"{field} must have at most six decimal places")
    return abs(exact)  # abs() turns Decimal('-0') into 0


def _usage_usd(value: Any) -> Decimal:
    """Measured usage rounds UP to the micro-dollar, so it never undercharges."""
    return abs(_decimal(value, "usage_usd").quantize(MICRO_USD, rounding=ROUND_CEILING))


def _micro(value: Decimal) -> int:
    return int(value.scaleb(6))


def _principal(value: Any) -> Principal:
    if isinstance(value, Principal):
        return value
    if isinstance(value, tuple) and len(value) == 2:
        return Principal(value[0], value[1])
    raise ValueError("principal must be a Principal or a (kind, id) tuple")


def _payer(principal: Principal, payer: Optional[str]) -> str:
    if payer is None:
        return DEFAULT_PAYER[principal.kind]
    if not isinstance(payer, str) or payer not in PAYERS:
        raise ValueError("payer must be leaf_trial, leaf_usage or byok")
    if (principal.kind == "guest") != (payer == "leaf_trial"):
        raise ValueError("leaf_trial is the only payer for guests and only guests use it")
    return payer


def _caps(daily_caps: Any) -> List[Tuple[str, Decimal]]:
    if isinstance(daily_caps, (str, bytes)) or not isinstance(daily_caps, (list, tuple)):
        raise ValueError("daily_caps must be a list of (counter_key, limit_usd) pairs")
    caps: List[Tuple[str, Decimal]] = []
    for item in daily_caps:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError("daily_caps must be a list of (counter_key, limit_usd) pairs")
        key = _text(item[0], "daily cap counter_key", MAX_CAP_KEY)
        caps.append((key, _exact_usd(item[1], "daily cap limit_usd")))
    if len({key for key, _ in caps}) != len(caps):
        raise ValueError("daily cap counter_key values must be unique")
    # One lock order for every transaction keeps concurrent reserves from
    # deadlocking on counter rows.
    return sorted(caps)


def _hold_uuid(value: Any) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str):
        try:
            return uuid.UUID(value)
        except ValueError:
            pass
    raise ValueError("hold_id must be a UUID")


def _is_free_grant(principal_kind: Any, principal_id: Any) -> bool:
    """True for a free AI grant principal ``('org', 'trial:...')``."""
    return (principal_kind == "org" and isinstance(principal_id, str)
            and principal_id.startswith(FREE_GRANT_PRINCIPAL_PREFIX))


def _attempts(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100:
        raise ValueError("max_attempts must be an integer from 1 to 100")
    return value


# --------------------------------------------------------------------------- #
# Transactions
# --------------------------------------------------------------------------- #
def _serializable(
    conn: Any, operation: Callable[[Any], _T], *, max_attempts: int,
    retry_unique: bool = False,
) -> _T:
    """Run ``operation`` in a fresh SERIALIZABLE transaction, retrying conflicts.

    The connection must be idle: this module owns the transaction boundary, so
    a caller's open transaction can never silently weaken the isolation level.
    ``retry_unique`` also retries a unique violation. That is safe only for
    operations that re-read every decision input; a concurrent insert that the
    stale snapshot missed is then observed on the retry.

    Each failed attempt rolls its transaction back completely, so no hold,
    counter or account change survives it. When all ``max_attempts`` fail with
    ``SerializationFailure`` or ``DeadlockDetected`` (for example sustained
    contention on the global ``trial_day`` counter), the last exception
    propagates with nothing written; HTTP callers map it to a retryable 503.
    """
    retryable: Tuple[type, ...] = (SerializationFailure, DeadlockDetected)
    if retry_unique:
        retryable += (UniqueViolation,)
    for attempt in range(max_attempts):
        if conn.info.transaction_status != pq.TransactionStatus.IDLE:
            raise RuntimeError("studio credits need an idle connection; they own the transaction")
        try:
            with conn.transaction():
                conn.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE READ WRITE")
                return operation(conn)
        except _Rollback as rollback:
            return rollback.result
        except retryable:
            if attempt + 1 >= max_attempts:
                raise
            time.sleep(random.uniform(0, min(0.005 * (2 ** attempt), 0.2)))
    raise AssertionError("transaction retry loop exhausted without returning or raising")


def _public_remaining(value: Decimal) -> Decimal:
    return value if value > 0 else Decimal("0.000000")


# --------------------------------------------------------------------------- #
# Accounts
# --------------------------------------------------------------------------- #
def ensure_account(
    conn: Any, principal: Any, *, granted_usd: Decimal,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> Account:
    """Create the account if absent. An existing grant is never changed here."""
    principal = _principal(principal)
    granted = _exact_usd(granted_usd, "granted_usd")
    attempts = _attempts(max_attempts)

    def operation(c: Any) -> Account:
        with c.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "INSERT INTO studio_credit_accounts (principal_kind, principal_id, granted_usd) "
                "VALUES (%s, %s, %s) ON CONFLICT (principal_kind, principal_id) DO NOTHING",
                (principal.kind, principal.id, granted),
            )
            row = cur.execute(
                "SELECT granted_usd, settled_usd FROM studio_credit_accounts "
                "WHERE principal_kind = %s AND principal_id = %s",
                (principal.kind, principal.id),
            ).fetchone()
        if row is None:
            raise LedgerInconsistent("studio credit account vanished after insert")
        return Account(principal, row["granted_usd"], row["settled_usd"])

    return _serializable(conn, operation, max_attempts=attempts, retry_unique=True)


def set_granted(
    conn: Any, principal: Any, *, granted_usd: Decimal,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    audit: Optional[Callable[[Any, Decimal, Account], None]] = None,
) -> Account:
    """Set an existing account's CUMULATIVE grant ceiling.

    Pass the total ever granted (for org usage: the plan's cumulative
    ceiling), never the current headroom: :func:`reserve` already computes
    ``remaining = granted - settled - open holds``, so passing headroom would
    subtract the spend twice. Fails closed with ``ValueError`` (nothing
    written) when the new grant is below ``settled_usd`` plus open holds.
    """
    principal = _principal(principal)
    granted = _exact_usd(granted_usd, "granted_usd")
    attempts = _attempts(max_attempts)

    def operation(c: Any) -> Account:
        with c.cursor(row_factory=dict_row) as cur:
            account = cur.execute(
                "SELECT granted_usd, settled_usd FROM studio_credit_accounts "
                "WHERE principal_kind = %s AND principal_id = %s FOR UPDATE",
                (principal.kind, principal.id),
            ).fetchone()
            if account is None:
                raise AccountNotFound("studio credit account not found")
            held = cur.execute(
                "SELECT COALESCE(SUM(amount_usd), 0) AS held FROM studio_credit_holds "
                "WHERE principal_kind = %s AND principal_id = %s AND settled_at IS NULL",
                (principal.kind, principal.id),
            ).fetchone()["held"]
            if granted < account["settled_usd"] + held:
                raise ValueError(
                    "granted_usd is a cumulative ceiling and must not be below "
                    "settled_usd plus open holds")
            row = cur.execute(
                "UPDATE studio_credit_accounts SET granted_usd = %s "
                "WHERE principal_kind = %s AND principal_id = %s "
                "RETURNING granted_usd, settled_usd",
                (granted, principal.kind, principal.id),
            ).fetchone()
        if row is None:
            raise AccountNotFound("studio credit account not found")
        updated = Account(principal, row["granted_usd"], row["settled_usd"])
        if audit is not None:
            # Same SERIALIZABLE transaction: the audit row and the grant change commit or roll back together.
            audit(c, account["granted_usd"], updated)
        return updated

    return _serializable(conn, operation, max_attempts=attempts)


# --------------------------------------------------------------------------- #
# Reserve
# --------------------------------------------------------------------------- #
def reserve(
    conn: Any, principal: Any, *, turn_ref: str,
    daily_caps: Sequence[Tuple[str, Decimal]] = (),
    min_usd: Decimal = DEFAULT_MIN_USD,
    max_hold_usd: Optional[Decimal] = None,
    payer: Optional[str] = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> Union[Hold, Refusal]:
    """Hold the principal's remaining credit for one turn, or refuse.

    The hold is ``remaining`` (guests, ``max_hold_usd=None``) or
    ``min(remaining, max_hold_usd)`` (org usage callers pass
    ``LEAF_TURN_BUDGET_MAX_USD`` to bound the reservation). The reservation
    fails with ``insufficient_credit`` when the remaining balance or the hold
    falls below ``min_usd``. Only the held amount is charged to the daily
    caps. Replaying the same ``turn_ref`` for the same principal while its hold
    is open returns that hold without charging anything again. A ``turn_ref``
    that belongs to another principal or to a settled turn is refused with
    ``turn_ref_used``. A refusal commits nothing. Exhausting ``max_attempts``
    on ``SerializationFailure`` or ``DeadlockDetected`` re-raises it with
    nothing written (callers answer a retryable 503).
    """
    principal = _principal(principal)
    turn_ref = _text(turn_ref, "turn_ref", MAX_TEXT)
    caps = _caps(daily_caps)
    minimum = _exact_usd(min_usd, "min_usd", positive=True)
    max_hold = (None if max_hold_usd is None
                else _exact_usd(max_hold_usd, "max_hold_usd", positive=True))
    payer = _payer(principal, payer)
    attempts = _attempts(max_attempts)

    def operation(c: Any) -> Union[Hold, Refusal]:
        with c.cursor(row_factory=dict_row) as cur:
            account = cur.execute(
                "SELECT granted_usd, settled_usd FROM studio_credit_accounts "
                "WHERE principal_kind = %s AND principal_id = %s FOR UPDATE",
                (principal.kind, principal.id),
            ).fetchone()
            if account is None:
                # No account means no credit: fail closed.
                return Refusal("insufficient_credit", Decimal("0.000000"))
            open_holds = cur.execute(
                "SELECT hold_id, turn_ref, amount_usd, payer FROM studio_credit_holds "
                "WHERE principal_kind = %s AND principal_id = %s AND settled_at IS NULL",
                (principal.kind, principal.id),
            ).fetchall()
            held = sum((row["amount_usd"] for row in open_holds), Decimal("0"))
            remaining = account["granted_usd"] - account["settled_usd"] - held

            same_turn = cur.execute(
                "SELECT hold_id FROM studio_credit_holds WHERE turn_ref = %s",
                (turn_ref,),
            ).fetchone()
            if same_turn is not None:
                for row in open_holds:
                    if row["hold_id"] == same_turn["hold_id"]:
                        return Hold(row["hold_id"], principal, turn_ref,
                                    row["amount_usd"], row["payer"])
                return Refusal("turn_ref_used", _public_remaining(remaining))
            if open_holds:
                return Refusal("turn_in_progress", _public_remaining(remaining))
            amount = remaining if max_hold is None else min(remaining, max_hold)
            if remaining < minimum or amount < minimum:
                return Refusal("insufficient_credit", _public_remaining(remaining))

            amount_micro = _micro(amount)
            day = cur.execute(
                "SELECT to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS day"
            ).fetchone()["day"]
            charged: List[str] = []
            for key, limit in caps:
                counter_key = f"{day}:{key}"
                result = _COUNTERS.consume_in_transaction(
                    c, namespace=COUNTER_NAMESPACE, key=counter_key,
                    amount=amount_micro, limit=_micro(limit),
                )
                if not result.accepted:
                    # Undo the caps already charged in this transaction.
                    raise _Rollback(Refusal("daily_cap", _public_remaining(remaining), key))
                charged.append(counter_key)

            hold_id = uuid.uuid4()
            cur.execute(
                "INSERT INTO studio_credit_holds "
                "(hold_id, principal_kind, principal_id, turn_ref, amount_usd, payer) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (hold_id, principal.kind, principal.id, turn_ref, amount, payer),
            )
            for counter_key in charged:
                cur.execute(
                    "INSERT INTO studio_credit_hold_caps (hold_id, counter_key, charged_micro) "
                    "VALUES (%s, %s, %s)",
                    (hold_id, counter_key, amount_micro),
                )
            return Hold(hold_id, principal, turn_ref, amount, payer)

    return _serializable(conn, operation, max_attempts=attempts, retry_unique=True)


# --------------------------------------------------------------------------- #
# Settle and sweep
# --------------------------------------------------------------------------- #
def settle(
    conn: Any, hold_id: Any, *, usage_usd: Optional[Decimal],
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> Settlement:
    """Settle one hold exactly once.

    Measured usage is rounded UP to the micro-dollar and charged with source
    ``turn_usage``; the unused part of the hold is released from every daily
    cap row in ``studio_credit_hold_caps``.

    - Overshoot (``usage_usd > hold``): the full usage is charged
      (``released_usd = 0``), added to ``studio_credit_accounts.settled_usd``,
      and the overshoot delta is added to every daily counter the hold charged
      without a limit, because the money is already spent. That is a direct
      ``UPDATE ... SET value = value + delta``: ``counters.py``
      ``consume_in_transaction(..., limit=None)`` cannot be used because
      PostgreSQL cannot infer the type of the untyped ``%(limit)s IS NULL``
      parameter (counters.py lines 73 and 77) and raises ``AmbiguousParameter``.
      A missing counter row raises ``LedgerInconsistent``.
    - Pre-dispatch failure (``TurnBusy``,
      ``TurnRejected(..., pre_harness=True)``): callers MUST pass
      ``usage_usd=Decimal("0")``. That writes ``charged_usd = 0``,
      ``released_usd = hold``, source ``turn_usage``, adds 0 to the account,
      releases 100% of every daily cap charge and frees the principal for a new
      hold. The ``turn_ref`` stays consumed (``turn_ref_used`` on reuse).
    - Outcome unknown or ``total_cost_usd`` missing: callers MUST pass
      ``usage_usd=None``. Record source ``full_hold`` and preserve the reserved
      amount on the hold for review. Charge zero for ``leaf_usage`` and the
      full amount for other payers. A free AI grant hold (principal
      ``('org', 'trial:...')``, payer ``leaf_usage``) is charged the full
      amount and keeps its daily cap charge, so a stale or interrupted grant
      turn swept by :func:`sweep` is never free. The caller alarms.

    Settling an already settled hold returns the stored result with
    ``replayed=True`` and changes nothing.
    """
    hold_uuid = _hold_uuid(hold_id)
    usage = None if usage_usd is None else _usage_usd(usage_usd)
    attempts = _attempts(max_attempts)

    def operation(c: Any) -> Settlement:
        with c.cursor(row_factory=dict_row) as cur:
            hold = cur.execute(
                "SELECT hold_id, principal_kind, principal_id, turn_ref, amount_usd, payer, "
                "settled_at, settled_usd FROM studio_credit_holds WHERE hold_id = %s FOR UPDATE",
                (hold_uuid,),
            ).fetchone()
            if hold is None:
                raise HoldNotFound("studio credit hold not found")
            amount = hold["amount_usd"]
            if hold["settled_at"] is not None:
                event = cur.execute(
                    "SELECT usd, source FROM studio_usage_events WHERE turn_ref = %s",
                    (hold["turn_ref"],),
                ).fetchone()
                if event is None or event["usd"] != hold["settled_usd"]:
                    raise LedgerInconsistent("settled hold has no matching usage event")
                charged = hold["settled_usd"]
                return Settlement(
                    hold["hold_id"], hold["turn_ref"], amount, charged,
                    max(amount - charged, Decimal("0.000000")), event["source"],
                    hold["payer"], True)

            if usage is None:
                # A reservation is not evidence of the customer's actual cost.
                # Paid org usage releases it; a free AI grant (and every other
                # payer) keeps the full hold, so an interrupted or swept grant
                # turn is never free and keeps its daily cap charge.
                source = "full_hold"
                releases = (hold["payer"] == "leaf_usage"
                            and not _is_free_grant(hold["principal_kind"], hold["principal_id"]))
                charged = Decimal("0.000000") if releases else amount
            else:
                charged, source = usage, "turn_usage"
            account = cur.execute(
                "UPDATE studio_credit_accounts SET settled_usd = settled_usd + %s "
                "WHERE principal_kind = %s AND principal_id = %s RETURNING settled_usd",
                (charged, hold["principal_kind"], hold["principal_id"]),
            ).fetchone()
            if account is None:
                raise LedgerInconsistent("hold has no credit account")

            caps = cur.execute(
                "SELECT counter_key, charged_micro FROM studio_credit_hold_caps "
                "WHERE hold_id = %s ORDER BY counter_key",
                (hold_uuid,),
            ).fetchall()
            charged_micro = _micro(charged)
            for cap in caps:
                delta = cap["charged_micro"] - charged_micro
                if delta > 0:
                    released = cur.execute(
                        f"UPDATE {COUNTER_TABLE} SET value = value - %s, updated_at = NOW() "
                        "WHERE namespace = %s AND counter_key = %s AND value >= %s "
                        "RETURNING value",
                        (delta, COUNTER_NAMESPACE, cap["counter_key"], delta),
                    ).fetchone()
                    if released is None:
                        raise LedgerInconsistent("daily cap counter is below the hold charge")
                elif delta < 0:
                    # The hold created this row. Add the overshoot without a
                    # limit (counters.py cannot bind limit=None server-side).
                    added = cur.execute(
                        f"UPDATE {COUNTER_TABLE} SET value = value + %s, updated_at = NOW() "
                        "WHERE namespace = %s AND counter_key = %s RETURNING value",
                        (-delta, COUNTER_NAMESPACE, cap["counter_key"]),
                    ).fetchone()
                    if added is None:
                        raise LedgerInconsistent("daily cap counter is missing for a charged hold")

            updated = cur.execute(
                "UPDATE studio_credit_holds SET settled_at = NOW(), settled_usd = %s "
                "WHERE hold_id = %s AND settled_at IS NULL",
                (charged, hold_uuid),
            )
            if updated.rowcount != 1:
                raise LedgerInconsistent("hold changed while locked")
            cur.execute(
                "INSERT INTO studio_usage_events "
                "(event_id, principal_kind, principal_id, turn_ref, usd, source, payer) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (uuid.uuid4(), hold["principal_kind"], hold["principal_id"],
                 hold["turn_ref"], charged, source, hold["payer"]),
            )
            return Settlement(
                hold_uuid, hold["turn_ref"], amount, charged,
                max(amount - charged, Decimal("0.000000")), source, hold["payer"], False)

    return _serializable(conn, operation, max_attempts=attempts)


def sweep(
    conn: Any, older_than_s: int, *, limit: int = 100,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> List[Settlement]:
    """Settle stale holds using the missing-usage policy for each payer.

    Each hold settles in its own transaction, so one failure cannot undo the
    others. A hold that a real settle closed first is skipped. Returns the
    settlements this sweep made, oldest first.
    """
    if isinstance(older_than_s, bool) or not isinstance(older_than_s, int) or older_than_s < 0:
        raise ValueError("older_than_s must be a non-negative integer")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_SWEEP_LIMIT:
        raise ValueError(f"limit must be an integer from 1 to {MAX_SWEEP_LIMIT}")
    attempts = _attempts(max_attempts)

    def stale(c: Any) -> List[uuid.UUID]:
        with c.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(
                "SELECT hold_id FROM studio_credit_holds WHERE settled_at IS NULL "
                "AND created_at < now() - make_interval(secs => %s::double precision) "
                "ORDER BY created_at, hold_id LIMIT %s",
                (older_than_s, limit),
            ).fetchall()
        return [row["hold_id"] for row in rows]

    settlements: List[Settlement] = []
    for stale_id in _serializable(conn, stale, max_attempts=attempts):
        result = settle(conn, stale_id, usage_usd=None, max_attempts=attempts)
        if not result.replayed:
            settlements.append(result)
    return settlements


# --------------------------------------------------------------------------- #
# Local-model turns: $0 credit, one usage row
# --------------------------------------------------------------------------- #
LOCAL_PROVIDER = "local_device"
LOCAL_OUTCOMES = ("completed", "failed")
LOCAL_CREDIT_USD = Decimal("0")
# The one concurrent local turn cap refuses before any model call; it is not a turn.
LOCAL_NO_ROW_ERRORS = frozenset({"local_turn_busy"})
MAX_TOKENS = 2 ** 62
MAX_DURATION_MS = 7 * 24 * 3600 * 1000
_LOCAL_MODEL_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:/-")


@dataclass(frozen=True)
class LocalUsage:
    event_id: uuid.UUID
    turn_ref: str
    device_id: uuid.UUID
    model: str
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    duration_ms: int
    outcome: str
    credit_usd: Decimal
    replayed: bool


def local_turn_outcome(error_code: Optional[str]) -> Optional[str]:
    """``completed`` / ``failed`` for a local turn's terminal, or None when the
    turn never started (``local_turn_busy``) and so writes no usage row."""
    if error_code is None:
        return "completed"
    return None if error_code in LOCAL_NO_ROW_ERRORS else "failed"


def _local_tokens(value: Any, field: str) -> Optional[int]:
    """A reported count or None. Never estimated: anything else is refused."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_TOKENS:
        raise ValueError(f"{field} must be None or a non-negative integer")
    return value


def _local_model(value: Any) -> str:
    _text(value, "model", 128)
    if value[0] in "._:/-" or any(char not in _LOCAL_MODEL_CHARS for char in value):
        raise ValueError("model must be a local model id")
    return value


def record_local_usage(
    conn: Any, principal: Any, *, turn_ref: str, device_id: Any, model: str,
    prompt_tokens: Optional[int], completion_tokens: Optional[int], duration_ms: int,
    outcome: str, max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> LocalUsage:
    """Write the one usage row of a local-model turn at exactly $0 credit.

    Touches no account, hold or daily cap, so a principal with no credit (or
    no account at all) still records its local turns. Idempotent on
    ``turn_ref``: a repeat returns the stored row with ``replayed=True`` and
    writes nothing; the same ``turn_ref`` under another principal, or one that
    ever held a hosted hold, raises ``ValueError`` with nothing written."""
    principal = _principal(principal)
    turn_ref = _text(turn_ref, "turn_ref", MAX_TEXT)
    device = _hold_uuid(device_id) if isinstance(device_id, (str, uuid.UUID)) else None
    if device is None:
        raise ValueError("device_id must be a UUID")
    model = _local_model(model)
    prompt = _local_tokens(prompt_tokens, "prompt_tokens")
    completion = _local_tokens(completion_tokens, "completion_tokens")
    if (isinstance(duration_ms, bool) or not isinstance(duration_ms, int)
            or not 0 <= duration_ms <= MAX_DURATION_MS):
        raise ValueError("duration_ms must be a non-negative integer")
    if outcome not in LOCAL_OUTCOMES:
        raise ValueError("outcome must be completed or failed")
    attempts = _attempts(max_attempts)

    def stored(row: Any, replayed: bool) -> LocalUsage:
        return LocalUsage(row["event_id"], row["turn_ref"], row["device_id"], row["model"],
                          row["prompt_tokens"], row["completion_tokens"], row["duration_ms"],
                          row["outcome"], row["credit_usd"], replayed)

    columns = ("event_id, principal_kind, principal_id, turn_ref, device_id, model, "
               "prompt_tokens, completion_tokens, duration_ms, outcome, credit_usd")

    def operation(c: Any) -> LocalUsage:
        with c.cursor(row_factory=dict_row) as cur:
            if cur.execute("SELECT 1 FROM studio_credit_holds WHERE turn_ref = %s",
                           (turn_ref,)).fetchone() is not None:
                raise ValueError("turn_ref belongs to a hosted turn")
            row = cur.execute(
                "INSERT INTO studio_local_usage_events "
                "(event_id, principal_kind, principal_id, turn_ref, provider, device_id, model, "
                "prompt_tokens, completion_tokens, duration_ms, outcome, credit_usd) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                f"ON CONFLICT (turn_ref) DO NOTHING RETURNING {columns}",
                (uuid.uuid4(), principal.kind, principal.id, turn_ref, LOCAL_PROVIDER, device,
                 model, prompt, completion, duration_ms, outcome, LOCAL_CREDIT_USD),
            ).fetchone()
            if row is not None:
                return stored(row, False)
            row = cur.execute(
                f"SELECT {columns} FROM studio_local_usage_events WHERE turn_ref = %s",
                (turn_ref,),
            ).fetchone()
            if row is None:
                raise LedgerInconsistent("local usage row vanished after a conflict")
            if (row["principal_kind"], row["principal_id"]) != (principal.kind, principal.id):
                raise ValueError("turn_ref belongs to another principal")
            return stored(row, True)

    return _serializable(conn, operation, max_attempts=attempts, retry_unique=True)
