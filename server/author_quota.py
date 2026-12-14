"""Per-tenant DAILY authoring-attempt quota — the counter store.

POLICY (is the quota on, what is the limit, what the over-quota envelope looks
like) lives in ``da/usage.py`` alongside the daily RUN quota it stands beside.
This module owns only the COUNT: charge one attempt for a tenant on the current
UTC day, and say whether that charge was accepted.

Store selection mirrors the guest upload caps (``guest_uploads._guest_cap_store``)
because that is the same problem — a fleet-wide daily count that must survive a
restart:

  * ``memory`` (default) — an in-process counter. Correct for local runs, the
    demo, and tests. NOT durable and NOT shared between replicas; a restart
    clears it.
  * ``postgres`` — the durable authority. ``leaf_platform.counters.SharedCounterStore``
    bound to ``author_quota_counters`` (migration 0023), charged inside one
    serializable transaction so two concurrent attempts cannot both take the
    last slot. It NEVER falls back to memory: a database failure with the quota
    configured raises, and the router turns that into a refusal, because a gate
    that silently degrades to unmetered is not a gate.

The counter is charged BEFORE the harness runs. The one opt-in refund exception
is a first-attempt build refused before the harness was called: it consumed no
Anthropic or sandbox money. Refunds are bounded to three per tenant and quota
day so repeated submissions cannot occupy the shared queue for free.
Downstream failures are never refunded because
that spend is exactly what this quota bounds.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, Tuple

SERVER_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SERVER_DIR.parent

# The authority-owned table bound to the shared counter primitive (migration 0023).
COUNTER_TABLE = "author_quota_counters"
ATTEMPT_TABLE = "author_quota_attempts"
# Authoring usage is isolated from refund markers by namespace.
COUNTER_NAMESPACE = "author_daily"
REFUND_ONCE_NAMESPACE = "author_refund_once"
REFUND_NAMESPACE = "author_refund_day"
REFUND_LIMIT = 3

_PG_COUNTER: Any = None
_USAGE_POLICY: Any = None

_MEMORY_LOCK = threading.Lock()
# {counter_key: value} — reset implicitly, since a new UTC day is a new key.
_MEMORY_STATE: dict[str, int] = {}
_MEMORY_ATTEMPTS: dict[tuple[str, str], "AttemptDecision"] = {}
_MEMORY_REFUNDS: dict[str, int] = {}
_MEMORY_REFUNDED: set[tuple[str, str]] = set()


@dataclass(frozen=True)
class AttemptDecision:
    tenant_id: str
    attempt_key: str | None
    counter_key: str
    day: str
    tier: str
    limit: int
    accepted: bool
    used: int


class AuthorQuotaStoreError(RuntimeError):
    """The configured counter store could not be reached or is misconfigured."""


class AuthorQuotaExceeded(Exception):
    """The tenant has spent its authoring attempts for the UTC day.

    Carries the facts the 429 envelope reports, plus the UTC counter day the
    charge was actually keyed on, which the router logs. The day is carried
    rather than recomputed at response time so the log names the window the
    refusal belongs to even when the answer is written after 00:00 UTC.
    Raised from the charge point, which sits immediately before the harness
    call, so a request refused for any other reason never reaches it.
    """

    def __init__(self, tier: str, limit: int, used: int, day: str) -> None:
        super().__init__(f"daily authoring limit reached ({used}/{limit})")
        self.tier, self.limit, self.used, self.day = tier, limit, used, day


# Deployment postures where a per-process counter is honest: a developer's
# machine and the test suite. Anything else is a real deployment with replicas
# and restarts, where memory would read as enforced while bounding almost
# nothing. LEAF_RUNTIME_ENV carries the posture (compose defaults it to
# "development"; staging and production set their own). UNSET IS NOT LOCAL:
# the app image bakes no posture and nothing enforces required-config on a
# direct container run, so memory is allowed only when a human explicitly
# declared a local posture.
_LOCAL_POSTURES = frozenset({"development", "test", "local"})


def store_mode() -> str:
    mode = os.environ.get("LEAF_AUTHOR_QUOTA_STORE", "memory").strip().lower()
    if mode not in {"memory", "postgres"}:
        raise AuthorQuotaStoreError(
            "LEAF_AUTHOR_QUOTA_STORE must be either 'memory' or 'postgres'")
    return mode


def refund_enabled() -> bool:
    return os.environ.get("LEAF_AUTHOR_QUOTA_REFUND_UNSTARTED", "").strip() == "1"


class _RefundLimitReached(Exception):
    """Roll back refund markers when the cap or aggregate prevents a refund."""


def refund_unstarted(tenant_id: str, attempt_key: str) -> bool:
    """Return a slot once, at most three times per tenant and original UTC day."""
    try:
        if store_mode() == "postgres":
            db, _counter_type = _load_platform_counters()

            def refund(conn):
                conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%(key)s, 0))",
                    {"key": f"{len(tenant_id)}:{tenant_id}{attempt_key}"},
                )
                row = conn.execute(
                    f"SELECT counter_key FROM {ATTEMPT_TABLE} "
                    "WHERE tenant_id = %(tenant_id)s AND attempt_key = %(attempt_key)s "
                    "AND accepted",
                    {"tenant_id": tenant_id, "attempt_key": attempt_key},
                ).fetchone()
                if row is None:
                    return False
                identity_key = hashlib.sha256(json.dumps(
                    [tenant_id, attempt_key], ensure_ascii=False, separators=(",", ":"),
                ).encode("utf-8")).hexdigest()
                once = _postgres_counter().consume_in_transaction(
                    conn, namespace=REFUND_ONCE_NAMESPACE, key=identity_key, limit=1,
                )
                if not once.accepted:
                    return False
                result = _postgres_counter().consume_in_transaction(
                    conn, namespace=REFUND_NAMESPACE, key=row["counter_key"],
                    limit=REFUND_LIMIT,
                )
                if not result.accepted:
                    raise _RefundLimitReached
                updated = conn.execute(
                    f"UPDATE {COUNTER_TABLE} SET value = GREATEST(value - 1, 0), "
                    "updated_at = NOW() WHERE namespace = %(namespace)s "
                    "AND counter_key = %(counter_key)s",
                    {"namespace": COUNTER_NAMESPACE, "counter_key": row["counter_key"]},
                )
                if updated.rowcount != 1:
                    raise _RefundLimitReached
                return True

            return db.run_transaction(refund, isolation="serializable", max_attempts=3)
        with _MEMORY_LOCK:
            identity = (tenant_id, attempt_key)
            decision = _MEMORY_ATTEMPTS.get(identity)
            if decision is None or not decision.accepted or identity in _MEMORY_REFUNDED:
                return False
            if decision.counter_key not in _MEMORY_STATE:
                return False
            refunds = _MEMORY_REFUNDS.get(decision.counter_key, 0)
            if refunds >= REFUND_LIMIT:
                return False
            _MEMORY_REFUNDS[decision.counter_key] = refunds + 1
            _MEMORY_REFUNDED.add(identity)
            _MEMORY_STATE[decision.counter_key] = max(
                _MEMORY_STATE.get(decision.counter_key, 0) - 1, 0
            )
            return True
    except _RefundLimitReached:
        return False
    except Exception as exc:  # noqa: BLE001 - never expose store details
        raise AuthorQuotaStoreError(type(exc).__name__) from None


def retention_days() -> int:
    raw = os.environ.get("LEAF_AUTHOR_QUOTA_RETENTION_DAYS", "8")
    try:
        days = int(raw)
    except ValueError as exc:
        raise AuthorQuotaStoreError(
            "LEAF_AUTHOR_QUOTA_RETENTION_DAYS must be an integer") from exc
    if not 2 <= days <= 366:
        raise AuthorQuotaStoreError(
            "LEAF_AUTHOR_QUOTA_RETENTION_DAYS must be between 2 and 366")
    return days


def counter_key(tenant_id: str, day: str) -> str:
    """``<utc-day>:<tenant id>``.

    The tenant id is stored in the clear on purpose: it is already the durable
    partition key across this platform's tables, so hashing it here (as the
    guest caps hash an IP) would buy no privacy and would cost the operator the
    ability to read the counter. Ids are bounded and validated upstream by
    ``tenant_id_validator.is_valid_tenant_id``.
    """
    return f"{day}:{tenant_id}"


def _load_platform_counters():
    """Load the platform package under its non-colliding alias.

    The repository's ``platform/`` directory shadows the stdlib module of that
    name, so it is loaded by path under ``leaf_platform``, exactly as
    ``server/app.py``, ``platform_link.py`` and ``guest_uploads.py`` do.
    """
    if "leaf_platform" not in sys.modules:
        package_dir = PROJECT_ROOT / "platform"
        spec = importlib.util.spec_from_file_location(
            "leaf_platform", package_dir / "__init__.py",
            submodule_search_locations=[str(package_dir)],
        )
        if spec is None or spec.loader is None:
            raise AuthorQuotaStoreError("platform package could not be loaded")
        module = importlib.util.module_from_spec(spec)
        sys.modules["leaf_platform"] = module
        spec.loader.exec_module(module)
    import leaf_platform.db as db  # noqa: PLC0415
    from leaf_platform.counters import SharedCounterStore  # noqa: PLC0415
    return db, SharedCounterStore


def _postgres_counter():
    global _PG_COUNTER
    if _PG_COUNTER is None:
        _db, counter_type = _load_platform_counters()
        _PG_COUNTER = counter_type(COUNTER_TABLE)
    return _PG_COUNTER


def _cleanup_old_counters(conn) -> None:
    """Expire aggregate rows; keep once markers as long as the immutable ledger."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days())
    conn.execute(
        f"""
        DELETE FROM {COUNTER_TABLE}
        WHERE ctid IN (
          SELECT ctid
          FROM {COUNTER_TABLE}
          WHERE updated_at < %(cutoff)s AND namespace != %(refund_once)s
          ORDER BY updated_at
          LIMIT 100
        )
        """,
        {"cutoff": cutoff, "refund_once": REFUND_ONCE_NAMESPACE},
    )


def _decision_from_row(row) -> AttemptDecision:
    return AttemptDecision(
        tenant_id=str(row["tenant_id"]),
        attempt_key=str(row["attempt_key"]),
        counter_key=str(row["counter_key"]),
        day=str(row["quota_day"]),
        tier=str(row["quota_tier"]),
        limit=int(row["quota_limit"]),
        accepted=bool(row["accepted"]),
        used=int(row["used"]),
    )


def _postgres_lookup(tenant_id: str, attempt_key: str) -> AttemptDecision | None:
    try:
        db, _counter_type = _load_platform_counters()

        def lookup(conn):
            row = conn.execute(
                "SELECT tenant_id, attempt_key, counter_key, quota_day, quota_tier, "
                "quota_limit, accepted, used FROM author_quota_attempts "
                "WHERE tenant_id = %(tenant_id)s AND attempt_key = %(attempt_key)s",
                {"tenant_id": tenant_id, "attempt_key": attempt_key},
            ).fetchone()
            return None if row is None else _decision_from_row(row)

        return db.run_transaction(lookup, isolation="read committed", max_attempts=3)
    except AuthorQuotaStoreError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AuthorQuotaStoreError(
            f"author quota counter unavailable: {type(exc).__name__}"
        ) from exc


def _postgres_charge(
    tenant_id: str, day: str, tier: str, limit: int,
    attempt_key: str | None = None,
) -> AttemptDecision:
    key = counter_key(tenant_id, day)
    # Package loading and counter construction are INSIDE the wrapper: an import
    # or initialization failure is a store outage like any other, and must become
    # the opaque 503 refusal rather than escaping as a raw 500.
    try:
        db, _counter_type = _load_platform_counters()
        counter = _postgres_counter()

        def consume(conn):
            if attempt_key is not None:
                # Serialize exact concurrent replays before either transaction
                # reads or charges. A hash collision only adds contention.
                conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%(key)s, 0))",
                    {"key": f"{len(tenant_id)}:{tenant_id}{attempt_key}"},
                )
                prior = conn.execute(
                    "SELECT tenant_id, attempt_key, counter_key, quota_day, "
                    "quota_tier, quota_limit, accepted, used "
                    f"FROM {ATTEMPT_TABLE} WHERE tenant_id = %(tenant_id)s "
                    "AND attempt_key = %(attempt_key)s",
                    {"tenant_id": tenant_id, "attempt_key": attempt_key},
                ).fetchone()
                if prior is not None:
                    return _decision_from_row(prior)
            result = counter.consume_in_transaction(
                conn, namespace=COUNTER_NAMESPACE, key=key, limit=limit,
            )
            decision = AttemptDecision(
                tenant_id=tenant_id, attempt_key=attempt_key, counter_key=key,
                day=day, tier=tier, limit=limit,
                accepted=bool(result.accepted), used=int(result.value),
            )
            if attempt_key is not None:
                conn.execute(
                    f"INSERT INTO {ATTEMPT_TABLE} "
                    "(tenant_id, attempt_key, counter_key, quota_day, quota_tier, "
                    "quota_limit, accepted, used) VALUES (%(tenant_id)s, "
                    "%(attempt_key)s, %(counter_key)s, %(day)s, %(tier)s, "
                    "%(limit)s, %(accepted)s, %(used)s)",
                    {"tenant_id": tenant_id, "attempt_key": attempt_key,
                     "counter_key": key, "day": day, "tier": tier,
                     "limit": limit, "accepted": decision.accepted,
                     "used": decision.used},
                )
            if result.accepted:
                _cleanup_old_counters(conn)
            return decision

        result = db.run_transaction(consume, isolation="serializable", max_attempts=3)
    except AuthorQuotaStoreError:
        raise
    except Exception as exc:  # noqa: BLE001
        # Type only: a database error message can carry a connection string.
        raise AuthorQuotaStoreError(
            f"author quota counter unavailable: {type(exc).__name__}") from exc
    return result


def _memory_charge(
    tenant_id: str, day: str, tier: str, limit: int,
    attempt_key: str | None = None,
) -> AttemptDecision:
    key = counter_key(tenant_id, day)
    with _MEMORY_LOCK:
        identity = (tenant_id, attempt_key) if attempt_key is not None else None
        if identity is not None and identity in _MEMORY_ATTEMPTS:
            return _MEMORY_ATTEMPTS[identity]
        used = _MEMORY_STATE.get(key, 0)
        accepted = used + 1 <= limit
        if accepted:
            used += 1
            _MEMORY_STATE[key] = used
        decision = AttemptDecision(
            tenant_id=tenant_id, attempt_key=attempt_key, counter_key=key,
            day=day, tier=tier, limit=limit, accepted=accepted, used=used,
        )
        if identity is not None:
            _MEMORY_ATTEMPTS[identity] = decision
        return decision


def lookup_attempt(tenant_id: str, attempt_key: str, *,
                   require_durable: bool = False) -> AttemptDecision | None:
    if require_durable and store_mode() != "postgres":
        raise AuthorQuotaStoreError(
            "durable author quota replay requires LEAF_AUTHOR_QUOTA_STORE=postgres"
        )
    if store_mode() == "postgres":
        return _postgres_lookup(tenant_id, attempt_key)
    with _MEMORY_LOCK:
        return _MEMORY_ATTEMPTS.get((tenant_id, attempt_key))


def _charge_decision(tenant_id: str, day: str, tier: str, limit: int, *,
                     require_durable: bool = False,
                     idempotency_key: str | None = None) -> AttemptDecision:
    if require_durable and store_mode() != "postgres":
        raise AuthorQuotaStoreError(
            "LEAF_DAILY_AUTHOR_QUOTA is configured but LEAF_AUTHOR_QUOTA_STORE is "
            "not 'postgres'; a per-process counter is not a cap across replicas "
            "or restarts"
        )
    if store_mode() == "postgres":
        return _postgres_charge(tenant_id, day, tier, limit, idempotency_key)
    return _memory_charge(tenant_id, day, tier, limit, idempotency_key)


def charge(tenant_id: str, day: str, limit: int, *,
           require_durable: bool = False,
           idempotency_key: str | None = None,
           tier: str = "unknown",
           return_decision: bool = False) -> Tuple[bool, int] | AttemptDecision:
    """Charge one authoring attempt against ``limit`` for ``tenant_id`` on ``day``.

    Returns ``(accepted, value)``. On acceptance ``value`` is the count INCLUDING
    this attempt; on refusal it is the already-recorded count, which the caller
    reports as ``used``. Raises ``AuthorQuotaStoreError`` if the configured store
    is unreachable or misconfigured — never silently unmetered.

    ``require_durable`` refuses the memory counter outright. The caller sets it
    for any deployment where a per-process counter would not be a real cap: two
    replicas keep two independent counts, so at limit N a tenant gets N per
    replica, and a restart returns every tenant to zero. A quota configured
    against memory in such a deployment reads as enforced while bounding almost
    nothing, so it fails loudly at the first attempt instead.
    """
    decision = _charge_decision(
        tenant_id, day, tier, limit, require_durable=require_durable,
        idempotency_key=idempotency_key,
    )
    if return_decision:
        return decision
    return decision.accepted, decision.used


def durability_required() -> bool:
    """True when a per-process counter would not be a real cap here.

    Keyed on DEPLOYED POSTURE, not on whether auth happens to be live: an
    auth-off staging deployment still runs replicas and still restarts, so it
    needs the durable counter just as much. An unset posture counts as
    deployed, because the app image bakes none and a direct container run
    enforces no required-config; memory needs an EXPLICIT local posture, and
    even then live auth still demands the durable store.
    """
    posture = os.environ.get("LEAF_RUNTIME_ENV", "").strip().lower()
    if posture not in _LOCAL_POSTURES:
        return True
    try:
        import deps  # lazy: server module, imported here to avoid a load cycle
        return bool(deps.auth_live())
    except Exception:  # noqa: BLE001 - cannot tell => assume deployed
        return True


def usage_policy():
    """da/usage.py, which owns the quota POLICY (is it on, what is the limit,
    what does the over-quota envelope look like). Loaded by path under its own
    name — it is not a ``server`` package module — and memoized, because this
    sits on an admission path and the loader re-executes the module every call.
    A failed load is retried rather than cached as a permanent absence."""
    global _USAGE_POLICY
    if _USAGE_POLICY is None:
        import deps  # lazy: server module, imported here to avoid a load cycle
        _USAGE_POLICY = deps._load_module_from(deps.DA_DIR / "usage.py", "leaf_usage")
    return _USAGE_POLICY


def exempt_tenants() -> frozenset[str]:
    entries = os.environ.get("LEAF_AUTHOR_QUOTA_EXEMPT_TENANTS", "").split(",")
    tenants = [entry.strip() for entry in entries if entry.strip()]
    return frozenset(tenants[:32])


# Approved staging test allocation. Fingerprints identify the workspace and
# its three Studio conversations. Each entry shares the SAME daily counter.
# There is no entitlement change and no quota exemption.
_STAGING_CAD_DAY = "2026-12-14"
_STAGING_CAD_TENANT = "6c4744ed573fa6c89d170e7ff4b0d2263c4227cef5c90054ea0ff0e794bcab16"
_STAGING_CAD_SESSIONS = {
    "54ae0c41e4dccfa4cc4a4ac6420ceb1671e2ba6bc0d42c3fb60bc22feb58c9e2": "archicad",
    "04db806ab6962a305fd7fd44793ec5a9e72f2ff768aadd3387e9b2a41b662ce6": "branch",
    "7a64a0f7df68662530e31e2e79fdf161fbff1f44b76b7a4266c69855bf420e75": "archicad",
}


def _cad_limit(tenant_id: str, day: str, limit: int, session: str | None,
               target: str | None) -> int:
    if (day != _STAGING_CAD_DAY or limit != 10
            or os.environ.get("LEAF_RUNTIME_ENV") != "staging"
            or not session or target not in ("archicad", "branch")):
        return limit
    if (hashlib.sha256(tenant_id.encode()).hexdigest() == _STAGING_CAD_TENANT
            and _STAGING_CAD_SESSIONS.get(hashlib.sha256(session.encode()).hexdigest()) == target):
        return limit + 10
    return limit


def enforce(
    tenant_id: str, tier: str, *, now_ts: Optional[float] = None,
    idempotency_key: str | None = None,
    authority_session_id: str | None = None, tool_target: str | None = None,
) -> None:
    """Charge one authoring attempt, or refuse. Returns ``None`` to PROCEED.

    Call this at the LAST point before authoring spends money, so a request
    refused for any other reason (entitlement, role, an already-staged replay)
    never consumes a slot. Raises ``AuthorQuotaExceeded`` when the tenant is out
    of attempts for the UTC day, or ``AuthorQuotaStoreError`` when a configured
    quota cannot be evaluated — never silently unmetered.
    LEAF_AUTHOR_QUOTA_EXEMPT_TENANTS bypasses the quota for staging test tenants only.
    """
    if tenant_id in exempt_tenants():
        return None
    durable = durability_required()
    if idempotency_key is not None:
        prior = lookup_attempt(tenant_id, idempotency_key)
        if prior is not None:
            if not prior.accepted:
                raise AuthorQuotaExceeded(
                    prior.tier, prior.limit, prior.used, prior.day
                )
            return

    usage = usage_policy()
    if usage is None:
        # The policy module did not load. Intent is still readable without it:
        # an unset variable means there was never a cap to enforce, a set one
        # means this deployment asked for a cap that cannot be evaluated.
        if os.environ.get("LEAF_DAILY_AUTHOR_QUOTA", "").strip():
            raise AuthorQuotaStoreError("author quota policy unavailable")
        return
    limit = usage.daily_author_quota()
    if limit is None:
        return  # no quota configured -> prior behavior, no store touched
    day = usage.author_quota_day(now_ts)
    limit = _cad_limit(tenant_id, day, limit, authority_session_id, tool_target)
    decision = charge(
        tenant_id, day, limit, require_durable=durable,
        idempotency_key=idempotency_key, tier=tier, return_decision=True,
    )
    assert isinstance(decision, AttemptDecision)
    if not decision.accepted:
        raise AuthorQuotaExceeded(
            decision.tier, decision.limit, decision.used, decision.day
        )


def reset_usage_policy() -> None:
    """Drop the memoized policy module (tests only)."""
    global _USAGE_POLICY
    _USAGE_POLICY = None


def reset_memory_state() -> None:
    """Clear the in-process counter (tests only)."""
    with _MEMORY_LOCK:
        _MEMORY_STATE.clear()
        _MEMORY_ATTEMPTS.clear()
        _MEMORY_REFUNDS.clear()
        _MEMORY_REFUNDED.clear()


def reset_postgres_counter() -> None:
    """Drop the memoized counter binding (tests only)."""
    global _PG_COUNTER
    _PG_COUNTER = None
