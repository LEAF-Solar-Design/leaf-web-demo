"""Per-tenant DAILY authoring quota (LEAF_DAILY_AUTHOR_QUOTA).

Mirrors the daily RUN quota suites (tests/test_hardening_quota.py for the gate,
tests/test_quota_shape.py for the wire shape), for the gate that bounds SERIAL
authoring sessions on the /api/author admission path.

Why this gate exists: R5 authoring runs the Agent SDK harness and enables the
operator-funded sandbox BEFORE any broker lease, and its broker test is
aps_live=false / usd_est=null, so neither the broker's USD spend cap nor the
daily RUN quota ever observes an authoring turn. The harness's per-session
ceilings bound ONE session; nothing bounded serial sessions.

WHERE THE CHARGE LIVES. Two lanes reach the authoring harness, so each is
metered at its own last-point-before-spend:
  * R5 (/api/author and /api/author/stage) both funnel through
    CustomizationService.stage, which charges immediately before _harness_stage.
    Everything deterministic has already refused by then -- invalid mode, blank
    description, missing binding, a tier without Build, a role authorize_stage
    denies, and an already-STAGED replay that returns its durable receipt without
    calling the harness -- so none of those spends a slot.
  * The legacy auth-off path calls the harness straight from _legacy_author, so
    the router meters it there.

Acceptance covered here:
  * absent/empty LEAF_DAILY_AUTHOR_QUOTA -> quota OFF, the counter store is
    never touched, and authoring behaves exactly as before;
  * a configured quota admits attempts up to N and REFUSES N+1 with HTTP 429 on
    BOTH R5 routes and on the legacy path;
  * a DIFFERENT tenant under its own cap is unaffected;
  * a new UTC day is a fresh window with no cron;
  * a refused attempt is NOT counted, and a retry that reaches the harness IS;
  * memory counters are refused wherever they would not be a real cap;
  * auth-off callers share ONE anonymous budget (the tenant id is a header);
  * a misconfigured/unreachable counter store fails CLOSED (503), never open;
  * the 429 body carries the shape the frontend already understands;
  * a refusal emits one greppable INFO line carrying the counter facts, on both
    metered lanes, so the cap can be audited from the log group at all.

Run:  cd server && python -m pytest tests/test_author_quota.py -q
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

SERVER_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import author_quota  # noqa: E402
import deps  # noqa: E402
from routers import author as author_router  # noqa: E402


def _load_usage():
    """da/usage.py, loaded the way the routers load it (it is not a `server`
    package module) — mirrors tests/test_quota_shape.py::_load_usage."""
    mod = deps._load_module_from(deps.DA_DIR / "usage.py", "leaf_usage_author_quota")
    assert mod is not None, "da/usage.py failed to import"
    return mod


@pytest.fixture(autouse=True)
def clean_counter_state(monkeypatch):
    monkeypatch.delenv("LEAF_DAILY_AUTHOR_QUOTA", raising=False)
    monkeypatch.delenv("LEAF_AUTHOR_QUOTA_EXEMPT_TENANTS", raising=False)
    monkeypatch.delenv("LEAF_AUTHOR_QUOTA_REFUND_UNSTARTED", raising=False)
    monkeypatch.delenv("LEAF_AUTHOR_QUOTA_STORE", raising=False)
    monkeypatch.delenv("LEAF_RUNTIME_ENV", raising=False)
    author_quota.reset_memory_state()
    author_quota.reset_postgres_counter()
    author_quota.reset_usage_policy()
    yield
    author_quota.reset_memory_state()
    author_quota.reset_postgres_counter()
    author_quota.reset_usage_policy()


@pytest.fixture
def allow_memory(monkeypatch):
    """Accept the memory counter. Live auth and deployed postures demand the
    durable one, which no unit test has; tests of THAT rule drive it directly."""
    monkeypatch.setattr(author_quota, "durability_required", lambda: False)


@pytest.fixture
def r5_author(monkeypatch, allow_memory):
    """The R5 /api/author route with the service replaced by a stand-in that
    charges exactly where the real CustomizationService.stage charges: last,
    immediately before the harness call. test_service_charges_immediately_before
    _the_harness_call pins that placement against the real source."""
    staged = []

    def fake_stage(
        *, tenant, description, mode, idempotency_key,
        authority_session_id=None, authority_turn_id=None,
    ):
        tier = author_router.entitlements.resolve_tier(tenant)
        author_quota.enforce(str(tenant), tier)
        staged.append({"tenant": tenant, "description": description,
                       "mode": mode, "idempotency_key": idempotency_key})
        return {"status": "staged"}

    monkeypatch.setattr(author_router.deps, "auth_live", lambda: True)
    monkeypatch.setattr(author_router, "customization_enabled", lambda *_: True)
    monkeypatch.setattr(
        author_router.deps, "stage_author_identity", lambda tenant, *_: tenant
    )
    monkeypatch.setattr(
        author_router.CustomizationService, "configured",
        classmethod(lambda cls: SimpleNamespace(stage=fake_stage)),
    )

    def call(tenant="tenant-a", key="request-a", description="make a tool"):
        return author_router.author(
            author_router.AuthorRequest(description=description),
            tenant=tenant, idempotency_key=key,
        )

    return SimpleNamespace(call=call, staged=staged)


@pytest.fixture
def legacy_author(monkeypatch, allow_memory):
    """The auth-off legacy path, which delegates to the harness when
    LEAF_AUTHOR_HARNESS_URL is set and so carries the same cap."""
    calls = []
    monkeypatch.setattr(author_router.deps, "auth_live", lambda: False)
    monkeypatch.setattr(author_router, "customization_enabled", lambda *_: False)
    monkeypatch.setattr(author_router, "_legacy_author",
                        lambda *_a: calls.append(True) or {"source": "template"})

    def call(tenant="tenant-a"):
        return author_router.author(
            author_router.AuthorRequest(description="make a tool"),
            tenant=tenant, idempotency_key="request-a",
        )

    return SimpleNamespace(call=call, calls=calls)


# --------------------------------------------------------------------------- #
# policy: the env switch (da/usage.py)
# --------------------------------------------------------------------------- #
def test_quota_is_off_unless_configured(monkeypatch):
    usage = _load_usage()
    monkeypatch.delenv("LEAF_DAILY_AUTHOR_QUOTA", raising=False)
    assert usage.daily_author_quota() is None
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "")
    assert usage.daily_author_quota() is None
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "   ")
    assert usage.daily_author_quota() is None


def test_configured_quota_parses_and_typos_fail_closed(monkeypatch):
    usage = _load_usage()
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "10")
    assert usage.daily_author_quota() == 10
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "0")
    assert usage.daily_author_quota() == 0        # a valid kill switch
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "-5")
    assert usage.daily_author_quota() == 0        # never unmetered
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "ten")
    assert usage.daily_author_quota() == 0        # never unmetered


def test_counter_day_is_the_utc_calendar_day():
    usage = _load_usage()
    # 2026-07-29T23:59:59Z and the second after it are different windows.
    assert usage.author_quota_day(1785369599.0) == "2026-07-29"
    assert usage.author_quota_day(1785369600.0) == "2026-07-30"


# --------------------------------------------------------------------------- #
# wire shape: what the frontend receives
# --------------------------------------------------------------------------- #
def test_author_quota_envelope_matches_the_daily_run_quota_shape():
    usage = _load_usage()
    runs = usage.daily_quota_envelope("tenant-a", "hosted_starter", 20, 20)
    author = usage.daily_author_envelope("tenant-a", "hosted_starter", 10, 10)

    # Same keys, same types, so no consumer needs a new branch.
    assert set(author) == set(runs)
    assert set(author["error"]) == set(runs["error"])
    assert author["error_code"] == "quota_exceeded"
    assert author["retryable"] is True
    assert author["ok"] is False
    assert (author["tier"], author["limit"], author["used"]) == ("hosted_starter", 10, 10)

    # Only the discriminator differs, top-level AND nested.
    assert runs["quota_kind"] == "daily_runs"
    assert author["quota_kind"] == "daily_author"
    assert author["error"]["quota_kind"] == "daily_author"
    assert "10/10" in author["message"] and "00:00 UTC" in author["message"]


def test_envelope_is_json_serializable_with_a_boolean_degraded_mode():
    usage = _load_usage()
    body = usage.daily_author_envelope("tenant-a", "demo", 1, 1)
    body["degraded_mode"] = False  # what the router puts on the wire
    assert json.loads(json.dumps(body))["degraded_mode"] is False


# --------------------------------------------------------------------------- #
# counter store
# --------------------------------------------------------------------------- #
def test_memory_is_default_and_postgres_is_explicit(monkeypatch):
    assert author_quota.store_mode() == "memory"
    monkeypatch.setenv("LEAF_AUTHOR_QUOTA_STORE", "postgres")
    assert author_quota.store_mode() == "postgres"


def test_invalid_store_mode_fails_closed(monkeypatch):
    monkeypatch.setenv("LEAF_AUTHOR_QUOTA_STORE", "typo")
    with pytest.raises(author_quota.AuthorQuotaStoreError, match="LEAF_AUTHOR_QUOTA_STORE"):
        author_quota.charge("tenant-a", "2026-07-30", 5)


def test_charge_counts_per_tenant_per_day():
    assert author_quota.charge("tenant-a", "2026-07-30", 2) == (True, 1)
    assert author_quota.charge("tenant-a", "2026-07-30", 2) == (True, 2)
    # third attempt refused, and the refusal does NOT increment the count
    assert author_quota.charge("tenant-a", "2026-07-30", 2) == (False, 2)
    assert author_quota.charge("tenant-a", "2026-07-30", 2) == (False, 2)
    # a different tenant has its own budget
    assert author_quota.charge("tenant-b", "2026-07-30", 2) == (True, 1)
    # a new UTC day is a fresh window, with no cron
    assert author_quota.charge("tenant-a", "2026-07-31", 2) == (True, 1)


def test_memory_charge_replays_an_admission_without_double_counting():
    assert author_quota.charge(
        "tenant-a", "2026-07-30", 2, idempotency_key="change-a"
    ) == (True, 1)
    assert author_quota.charge(
        "tenant-a", "2026-07-30", 2, idempotency_key="change-a"
    ) == (True, 1)
    assert author_quota.charge(
        "tenant-a", "2026-07-30", 2, idempotency_key="change-b"
    ) == (True, 2)


def test_memory_charge_replays_a_refusal_without_changing_the_counter():
    assert author_quota.charge(
        "tenant-a", "2026-07-30", 1, idempotency_key="change-a"
    ) == (True, 1)
    assert author_quota.charge(
        "tenant-a", "2026-07-30", 1, idempotency_key="change-b"
    ) == (False, 1)


def test_memory_attempt_identity_is_tenant_scoped_and_policy_immutable():
    assert author_quota.charge(
        "tenant-a", "2026-07-30", 1, idempotency_key="change-a",
        tier="hosted_pro",
    ) == (True, 1)
    # The same attempt keeps its admitted outcome after midnight and after a
    # tier or limit change. It does not consume the new day's counter.
    assert author_quota.charge(
        "tenant-a", "2026-07-31", 0, idempotency_key="change-a", tier="demo"
    ) == (True, 1)
    assert "2026-07-31:tenant-a" not in author_quota._MEMORY_STATE
    # Another tenant may use the same caller key without inheriting the result.
    assert author_quota.charge(
        "tenant-b", "2026-07-31", 0, idempotency_key="change-a", tier="demo"
    ) == (False, 0)
    assert author_quota.charge(
        "tenant-a", "2026-07-30", 1, idempotency_key="change-b"
    ) == (False, 1)


@pytest.mark.parametrize("raw, enabled", [
    (None, False), ("", False), ("0", False), ("true", False),
    ("01", False), ("1", True), (" 1 ", True),
])
def test_refund_switch_is_explicit(monkeypatch, raw, enabled):
    if raw is not None:
        monkeypatch.setenv("LEAF_AUTHOR_QUOTA_REFUND_UNSTARTED", raw)
    assert author_quota.refund_enabled() is enabled


def test_memory_refund_is_once_tenant_scoped_and_frees_a_slot():
    day = "2026-07-30"
    for tenant, key in (("tenant-a", "one"), ("tenant-a", "two"),
                        ("tenant-b", "one")):
        assert author_quota.charge(tenant, day, 2, idempotency_key=key)[0]
    assert author_quota.charge("tenant-a", day, 2, idempotency_key="refused") == (False, 2)
    other = author_quota.lookup_attempt("tenant-a", "two")
    refused = author_quota.lookup_attempt("tenant-a", "refused")
    assert author_quota.refund_unstarted("tenant-a", "refused") is False
    assert author_quota.refund_unstarted("tenant-a", "missing") is False
    assert author_quota.refund_unstarted("tenant-a", "one") is True
    assert author_quota.refund_unstarted("tenant-a", "one") is False
    assert author_quota._MEMORY_STATE == {f"{day}:tenant-a": 1, f"{day}:tenant-b": 1}
    assert author_quota.lookup_attempt("tenant-a", "two") == other
    assert author_quota.lookup_attempt("tenant-a", "refused") == refused
    assert author_quota.lookup_attempt("tenant-b", "one") is not None
    original = author_quota.lookup_attempt("tenant-a", "one")
    assert original is not None and original.accepted
    assert author_quota.charge("tenant-a", day, 2, idempotency_key="one",
                               return_decision=True) == original
    assert author_quota._MEMORY_STATE[f"{day}:tenant-a"] == 1
    assert author_quota.charge("tenant-a", day, 2, idempotency_key="new") == (True, 2)


def test_memory_refund_clamps_at_zero_and_uses_original_day():
    author_quota.charge("tenant-a", "2026-07-30", 1, idempotency_key="old")
    author_quota.charge("tenant-a", "2026-07-31", 1, idempotency_key="new")
    author_quota._MEMORY_STATE["2026-07-30:tenant-a"] = 0
    assert author_quota.refund_unstarted("tenant-a", "old") is True
    assert author_quota.refund_unstarted("tenant-a", "old") is False
    assert author_quota._MEMORY_STATE == {
        "2026-07-30:tenant-a": 0, "2026-07-31:tenant-a": 1,
    }


def test_concurrent_memory_refunds_return_exactly_one_slot():
    author_quota.charge("tenant-a", "2026-07-30", 1, idempotency_key="one")
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda _: author_quota.refund_unstarted("tenant-a", "one"), range(32)
        ))
    assert results.count(True) == 1
    assert author_quota._MEMORY_STATE == {"2026-07-30:tenant-a": 0}
    assert author_quota.charge("tenant-a", "2026-07-30", 1, idempotency_key="new") == (True, 1)


def test_memory_missing_aggregate_does_not_consume_refund():
    author_quota.charge("tenant-a", "2026-07-30", 1, idempotency_key="one")
    author_quota._MEMORY_STATE.clear()
    assert author_quota.refund_unstarted("tenant-a", "one") is False
    assert author_quota._MEMORY_REFUNDED == set()
    assert author_quota._MEMORY_REFUNDS == {}
    assert author_quota.lookup_attempt("tenant-a", "one").accepted


def test_counter_retention_preserves_refund_once_markers():
    calls = []
    connection = SimpleNamespace(execute=lambda sql, params: calls.append((sql, params)))
    author_quota._cleanup_old_counters(connection)
    assert len(calls) == 1
    sql, params = calls[0]
    assert "namespace != %(refund_once)s" in sql
    assert params["refund_once"] == "author_refund_once"
    assert "author_quota_attempts" not in sql


def test_memory_refund_limit_preserves_charge_and_is_tenant_and_day_scoped():
    day = "2026-07-30"
    for index in range(4):
        key = f"attempt-{index}"
        assert author_quota.charge("tenant-a", day, 1, idempotency_key=key) == (True, 1)
        assert author_quota.refund_unstarted("tenant-a", key) is (index < 3)
    fourth = author_quota.lookup_attempt("tenant-a", "attempt-3")
    assert fourth is not None and fourth.accepted
    assert author_quota.refund_unstarted("tenant-a", "attempt-3") is False
    assert author_quota.lookup_attempt("tenant-a", "attempt-3") == fourth
    assert author_quota.charge("tenant-a", day, 1, idempotency_key="refused") == (False, 1)
    assert author_quota.refund_unstarted("tenant-a", "refused") is False
    assert author_quota._MEMORY_REFUNDS == {f"{day}:tenant-a": 3}
    for tenant, quota_day in (("tenant-b", day), ("tenant-a", "2026-07-31")):
        assert author_quota.charge(tenant, quota_day, 1, idempotency_key="fresh") == (True, 1)
        assert author_quota.refund_unstarted(tenant, "fresh") is True
        assert author_quota._MEMORY_STATE[f"{quota_day}:{tenant}"] == 0
    assert author_quota._MEMORY_STATE[f"{day}:tenant-a"] == 1
    author_quota.reset_memory_state()
    assert author_quota._MEMORY_REFUNDS == {}
    assert author_quota._MEMORY_REFUNDED == set()
    author_quota.charge("tenant-a", day, 1, idempotency_key="after-reset")
    assert author_quota.refund_unstarted("tenant-a", "after-reset") is True


def test_concurrent_memory_refunds_of_different_attempts_respect_daily_limit():
    for index in range(8):
        author_quota.charge("tenant-a", "2026-07-30", 8, idempotency_key=str(index))
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda index: author_quota.refund_unstarted("tenant-a", str(index)), range(8)
        ))
    assert results.count(True) == 3
    assert author_quota._MEMORY_STATE == {"2026-07-30:tenant-a": 5}
    assert len(author_quota._MEMORY_ATTEMPTS) == 8
    assert len(author_quota._MEMORY_REFUNDED) == 3


@pytest.mark.parametrize("accepted", [True, False])
def test_postgres_refund_locks_reads_then_marks_and_decrements(monkeypatch, accepted):
    monkeypatch.setenv("LEAF_AUTHOR_QUOTA_STORE", "postgres")
    calls = []
    transactions = []

    class Connection:
        def execute(self, sql, params):
            calls.append((" ".join(sql.split()), params))
            return SimpleNamespace(rowcount=1, fetchone=lambda: (
                {"counter_key": "2026-07-30:tenant-a"} if accepted else None
            ))

    class Database:
        @staticmethod
        def run_transaction(operation, **kwargs):
            transactions.append(kwargs)
            return operation(Connection())

    def consume(conn, **kwargs):
        assert isinstance(conn, Connection)
        calls.append(("consume", kwargs))
        return SimpleNamespace(accepted=True)

    monkeypatch.setattr(author_quota, "_postgres_counter", lambda: SimpleNamespace(
        consume_in_transaction=consume,
    ))
    monkeypatch.setattr(author_quota, "_load_platform_counters", lambda: (Database(), object))
    assert author_quota.refund_unstarted("tenant-a", "one") is accepted
    assert transactions == [{"isolation": "serializable", "max_attempts": 3}]
    assert calls[0] == (
        "SELECT pg_advisory_xact_lock(hashtextextended(%(key)s, 0))",
        {"key": "8:tenant-aone"},
    )
    assert calls[1] == (
        "SELECT counter_key FROM author_quota_attempts WHERE tenant_id = %(tenant_id)s "
        "AND attempt_key = %(attempt_key)s AND accepted",
        {"tenant_id": "tenant-a", "attempt_key": "one"},
    )
    if accepted:
        assert calls[2] == (
            "consume", {"namespace": "author_refund_once", "key": hashlib.sha256(
                b'["tenant-a","one"]').hexdigest(), "limit": 1},
        )
        assert calls[3] == (
            "consume", {"namespace": "author_refund_day", "key": "2026-07-30:tenant-a", "limit": 3},
        )
        assert calls[4] == (
            "UPDATE author_quota_counters SET value = GREATEST(value - 1, 0), "
            "updated_at = NOW() WHERE namespace = %(namespace)s AND counter_key = %(counter_key)s",
            {"namespace": "author_daily", "counter_key": "2026-07-30:tenant-a"},
        )
    assert len(calls) == (5 if accepted else 2)


@pytest.mark.parametrize("failure_point", ["load", "select", "consume", "update"])
def test_postgres_refund_errors_expose_only_type(monkeypatch, failure_point):
    monkeypatch.setenv("LEAF_AUTHOR_QUOTA_STORE", "postgres")

    def fail():
        raise RuntimeError("postgres://user:secret@host/db")

    class Connection:
        def execute(self, sql, params):
            if sql.startswith(failure_point.upper()):
                fail()
            return SimpleNamespace(fetchone=lambda: {"counter_key": "original-day:tenant-a"})

    class Database:
        @staticmethod
        def run_transaction(operation, **kwargs):
            return operation(Connection())

    def load():
        if failure_point == "load":
            fail()
        return Database(), object

    def consume(*_args, **_kwargs):
        if failure_point == "consume":
            fail()
        return SimpleNamespace(accepted=True)

    monkeypatch.setattr(author_quota, "_postgres_counter", lambda: SimpleNamespace(
        consume_in_transaction=consume,
    ))
    monkeypatch.setattr(author_quota, "_load_platform_counters", load)
    with pytest.raises(author_quota.AuthorQuotaStoreError) as caught:
        author_quota.refund_unstarted("tenant-a", "one")
    assert str(caught.value) == "RuntimeError"


@pytest.mark.parametrize("aggregate_exists", [True, False])
def test_postgres_refund_cap_rolls_back_markers_and_preserves_ledger(monkeypatch, aggregate_exists):
    monkeypatch.setenv("LEAF_AUTHOR_QUOTA_STORE", "postgres")
    attempts = {str(index): {"counter_key": "2026-07-30:tenant-a"} for index in range(4)}
    counters = {("author_daily", "2026-07-30:tenant-a"): 4}
    rollbacks = []

    class Connection:
        def execute(self, sql, params):
            assert not sql.startswith(("DELETE", "UPDATE author_quota_attempts"))
            if sql.startswith("SELECT counter_key"):
                assert params["tenant_id"] == "tenant-a"
                row = attempts.get(params["attempt_key"])
                return SimpleNamespace(fetchone=lambda: row)
            if sql.startswith("UPDATE"):
                if not aggregate_exists:
                    return SimpleNamespace(rowcount=0)
                identity = (params["namespace"], params["counter_key"])
                counters[identity] = max(counters[identity] - 1, 0)
            return SimpleNamespace(rowcount=1, fetchone=lambda: None)

    class Database:
        @staticmethod
        def run_transaction(operation, **kwargs):
            assert kwargs == {"isolation": "serializable", "max_attempts": 3}
            saved_attempts, saved_counters = dict(attempts), dict(counters)
            try:
                return operation(Connection())
            except Exception:
                attempts.clear()
                attempts.update(saved_attempts)
                counters.clear()
                counters.update(saved_counters)
                rollbacks.append(True)
                raise

    def consume(conn, *, namespace, key, limit):
        assert isinstance(conn, Connection)
        assert (namespace, limit) in {("author_refund_once", 1), ("author_refund_day", 3)}
        identity = (namespace, key)
        value = counters.get(identity, 0)
        if value >= limit:
            return SimpleNamespace(accepted=False)
        counters[identity] = value + 1
        return SimpleNamespace(accepted=True)

    monkeypatch.setattr(author_quota, "_load_platform_counters", lambda: (Database(), object))
    monkeypatch.setattr(author_quota, "_postgres_counter", lambda: SimpleNamespace(
        consume_in_transaction=consume,
    ))
    assert author_quota.refund_unstarted("tenant-a", "missing") is False
    for index in range(4):
        assert author_quota.refund_unstarted("tenant-a", str(index)) is (aggregate_exists and index < 3)
    assert len(attempts) == 4
    if not aggregate_exists:
        assert rollbacks == [True] * 4
        assert counters == {("author_daily", "2026-07-30:tenant-a"): 4}
        return
    assert rollbacks == [True]
    assert author_quota.refund_unstarted("tenant-a", "0") is False
    assert counters == {
        ("author_daily", "2026-07-30:tenant-a"): 1,
        ("author_refund_day", "2026-07-30:tenant-a"): 3,
        **{("author_refund_once", hashlib.sha256(json.dumps(
            ["tenant-a", str(index)], separators=(",", ":"),
        ).encode()).hexdigest()): 1 for index in range(3)},
    }
    assert author_quota.refund_unstarted("tenant-a", "3") is False
    assert "3" in attempts


def test_counter_key_carries_day_and_tenant():
    assert author_quota.counter_key("tenant-a", "2026-07-30") == "2026-07-30:tenant-a"


def test_memory_counter_is_refused_when_durability_is_required():
    """Two replicas keep two independent memory counts and a restart clears both,
    so a quota configured against memory in a real deployment reads as enforced
    while bounding almost nothing. It fails loudly instead."""
    with pytest.raises(author_quota.AuthorQuotaStoreError, match="LEAF_AUTHOR_QUOTA_STORE"):
        author_quota.charge("tenant-a", "2026-07-30", 5, require_durable=True)
    # ...and nothing was counted by the refused call.
    assert author_quota.charge("tenant-a", "2026-07-30", 5) == (True, 1)


@pytest.mark.parametrize("posture", ["staging", "production", "prod-eu", "anything-else"])
def test_deployed_postures_require_the_durable_counter(monkeypatch, posture):
    """Keyed on deployed posture, NOT on whether auth is live: an auth-off
    staging deployment still runs replicas and still restarts."""
    monkeypatch.setenv("LEAF_RUNTIME_ENV", posture)
    monkeypatch.setattr(deps, "auth_live", lambda: False)
    assert author_quota.durability_required() is True


@pytest.mark.parametrize("posture", ["development", "test", "local", "  DEVELOPMENT  "])
def test_local_postures_accept_the_memory_counter(monkeypatch, posture):
    monkeypatch.setenv("LEAF_RUNTIME_ENV", posture)
    monkeypatch.setattr(deps, "auth_live", lambda: False)
    assert author_quota.durability_required() is False


def test_an_undeclared_posture_requires_the_durable_counter(monkeypatch):
    """Unset is NOT local: the app image bakes no posture and a direct container
    run enforces no required-config, so a deployment that opts into the quota
    with no declared posture would otherwise meter per process. Memory needs an
    EXPLICIT local posture — auth state does not soften this."""
    monkeypatch.delenv("LEAF_RUNTIME_ENV", raising=False)
    monkeypatch.setattr(deps, "auth_live", lambda: False)
    assert author_quota.durability_required() is True


def test_a_local_posture_still_requires_durability_under_live_auth(monkeypatch):
    """A deployment claiming `development` while running live auth is a
    misdeclaration, and money-side the safe reading is `deployed`."""
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "development")
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    assert author_quota.durability_required() is True


def test_migration_matches_the_shared_counter_contract():
    sql = (PROJECT_ROOT / "platform" / "migrations" /
           "0023_author_quota_counters.sql").read_text(encoding="utf-8")
    assert f"CREATE TABLE IF NOT EXISTS {author_quota.COUNTER_TABLE}" in sql
    for column in ("namespace", "counter_key", "value", "updated_at"):
        assert column in sql
    assert "PRIMARY KEY (namespace, counter_key)" in sql

    admission_sql = (PROJECT_ROOT / "platform" / "migrations" /
                     "0027_author_quota_idempotency.sql").read_text(
                         encoding="utf-8"
                     )
    assert f"CREATE TABLE IF NOT EXISTS {author_quota.ATTEMPT_TABLE}" in admission_sql
    for column in (
        "tenant_id", "attempt_key", "counter_key", "quota_day", "quota_tier",
        "quota_limit", "accepted", "used",
    ):
        assert column in admission_sql
    assert "PRIMARY KEY (tenant_id, attempt_key)" in admission_sql
    assert "author_quota_attempts_immutable" in admission_sql
    assert "BEFORE UPDATE OR DELETE" in admission_sql


@pytest.mark.parametrize("accepted", [True, False])
def test_postgres_replay_returns_stored_policy_without_recharging(
    monkeypatch, accepted
):
    stored = {
        "tenant_id": "tenant-a", "attempt_key": "change-a",
        "counter_key": "2026-07-30:tenant-a", "quota_day": "2026-07-30",
        "quota_tier": "hosted_pro", "quota_limit": 1,
        "accepted": accepted, "used": 1,
    }
    calls = []

    class Cursor:
        def fetchone(self):
            return stored

    class Connection:
        def execute(self, sql, params):
            calls.append((sql, params))
            if "pg_advisory_xact_lock" in sql:
                return Cursor()
            if "FROM author_quota_attempts" in sql:
                return Cursor()
            raise AssertionError("stored replay must not touch the aggregate counter")

    class Database:
        @staticmethod
        def run_transaction(operation, **_kwargs):
            return operation(Connection())

    monkeypatch.setattr(
        author_quota, "_load_platform_counters", lambda: (Database(), object)
    )
    monkeypatch.setattr(
        author_quota, "_postgres_counter",
        lambda: SimpleNamespace(
            consume_in_transaction=lambda *_args, **_kwargs: (
                _ for _ in ()
            ).throw(AssertionError("counter must not charge"))
        ),
    )
    decision = author_quota._postgres_charge(
        "tenant-a", "2026-08-01", "demo", 99, "change-a"
    )
    assert (decision.accepted, decision.day, decision.tier, decision.limit) == (
        accepted, "2026-07-30", "hosted_pro", 1,
    )
    query_params = [params for sql, params in calls if "FROM author_quota_attempts" in sql]
    assert query_params == [{"tenant_id": "tenant-a", "attempt_key": "change-a"}]


def test_retention_window_is_bounded(monkeypatch):
    assert author_quota.retention_days() == 8
    monkeypatch.setenv("LEAF_AUTHOR_QUOTA_RETENTION_DAYS", "2")
    assert author_quota.retention_days() == 2
    monkeypatch.setenv("LEAF_AUTHOR_QUOTA_RETENTION_DAYS", "1")
    with pytest.raises(author_quota.AuthorQuotaStoreError):
        author_quota.retention_days()
    monkeypatch.setenv("LEAF_AUTHOR_QUOTA_RETENTION_DAYS", "nope")
    with pytest.raises(author_quota.AuthorQuotaStoreError):
        author_quota.retention_days()


# --------------------------------------------------------------------------- #
# enforce(): the charge point itself
# --------------------------------------------------------------------------- #
def test_enforce_is_a_no_op_without_a_configured_quota(monkeypatch, allow_memory):
    def explode(*_a, **_k):
        raise AssertionError("counter store must not be touched with no quota")

    monkeypatch.setattr(author_quota, "charge", explode)
    for _ in range(5):
        assert author_quota.enforce("tenant-a", "hosted_starter") is None


def test_staging_cad_allocation_shares_a_daily_ceiling_and_expires(monkeypatch, allow_memory):
    import hashlib
    from datetime import datetime, timezone

    def fp(value):
        return hashlib.sha256(value.encode()).hexdigest()

    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "10")
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    monkeypatch.setattr(author_quota, "_STAGING_CAD_TENANT", fp("tenant"))
    monkeypatch.setattr(author_quota, "_STAGING_CAD_SESSIONS",
                        {fp("a"): "archicad", fp("b"): "branch", fp("c"): "archicad"})
    end = datetime(2026, 12, 15, tzinfo=timezone.utc).timestamp()

    def charge(session=None, target=None, key=None, tenant="tenant", ts=end - 1):
        author_quota.enforce(tenant, "hosted_starter", now_ts=ts, idempotency_key=key,
                             authority_session_id=session, tool_target=target)

    for _ in range(10):
        charge()
        charge(tenant="other")
    for args in [(), ("a", "branch"), ("b", "revit"), ("unknown", "archicad")]:
        with pytest.raises(author_quota.AuthorQuotaExceeded):
            charge(*args)
    with pytest.raises(author_quota.AuthorQuotaExceeded):
        charge("a", "archicad", tenant="other")
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "production")
    with pytest.raises(author_quota.AuthorQuotaExceeded):
        charge("a", "archicad")
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    for i in range(10):
        session = "abc"[i % 3]
        target = "branch" if session == "b" else "archicad"
        charge(session, target, f"job-{i}")
        charge(session, target, f"job-{i}")
    with pytest.raises(author_quota.AuthorQuotaExceeded) as full:
        charge("b", "branch")
    assert (full.value.used, full.value.limit) == (20, 20)
    for _ in range(10):
        charge(ts=end)
    with pytest.raises(author_quota.AuthorQuotaExceeded) as reset:
        charge("a", "archicad", ts=end)
    assert reset.value.limit == 10


def test_enforce_raises_with_the_facts_the_envelope_reports(monkeypatch, allow_memory):
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "2")
    author_quota.enforce("tenant-a", "hosted_starter")
    author_quota.enforce("tenant-a", "hosted_starter")
    with pytest.raises(author_quota.AuthorQuotaExceeded) as caught:
        author_quota.enforce("tenant-a", "hosted_starter")
    assert (caught.value.tier, caught.value.limit, caught.value.used) == (
        "hosted_starter", 2, 2)


def test_enforce_admitted_replay_survives_midnight_and_policy_change(
    monkeypatch, allow_memory
):
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "1")
    assert author_quota.enforce(
        "tenant-a", "hosted_pro", now_ts=1785369599.0,
        idempotency_key="change-a",
    ) is None
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "0")
    assert author_quota.enforce(
        "tenant-a", "demo", now_ts=1785369600.0,
        idempotency_key="change-a",
    ) is None
    assert "2026-07-30:tenant-a" not in author_quota._MEMORY_STATE


def test_enforce_refused_replay_keeps_original_day_tier_and_limit(
    monkeypatch, allow_memory
):
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "0")
    with pytest.raises(author_quota.AuthorQuotaExceeded) as first:
        author_quota.enforce(
            "tenant-a", "demo", now_ts=1785283200.0,
            idempotency_key="change-a",
        )
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "100")
    with pytest.raises(author_quota.AuthorQuotaExceeded) as replay:
        author_quota.enforce(
            "tenant-a", "hosted_pro", now_ts=1785369600.0,
            idempotency_key="change-a",
        )
    assert (replay.value.day, replay.value.tier, replay.value.limit,
            replay.value.used) == (
        first.value.day, "demo", 0, 0,
    )


def test_enforce_fails_closed_when_the_policy_module_is_missing(monkeypatch, allow_memory):
    monkeypatch.setattr(author_quota, "usage_policy", lambda: None)

    # No cap was ever asked for -> nothing to enforce, prior behavior.
    assert author_quota.enforce("tenant-a", "demo") is None

    # A cap WAS asked for and cannot be evaluated -> refuse, never unmetered.
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "5")
    with pytest.raises(author_quota.AuthorQuotaStoreError):
        author_quota.enforce("tenant-a", "demo")


@pytest.mark.parametrize("url,secret,misconfigured", [
    ("", "s3cret", True),                      # no URL at all
    ("   ", "s3cret", True),                   # whitespace-only URL
    ("harness.internal:8150", "s3cret", True), # no http(s) scheme -> requests refuses client-side
    ("http://harness.internal:bad", "s3cret", True),   # invalid port -> InvalidURL at prepare
    ("http://[::1", "s3cret", True),           # malformed IPv6 literal -> urlsplit raises
    ("http://harness.internal:8150", "", True),    # blank secret -> the caller gate 401s every retry
    ("http://harness.internal:8150", "  \r\n", True),
    ("http://harness.internal:8150", "secret\r\nX-Injected: yes", True),  # header-invalid secret
    ("http://harness.internal:8150", "s3cret-☃", True),  # non-Latin-1: http.client can never send it
    ("http://harness.internal:8150", "sécret", False),   # Latin-1 non-ASCII IS sendable
    ("http://harness.internal:8150", "s3cret", False),
    ("https://harness.internal:8150/", "s3cret", False),
    ("  http://harness.internal:8150  ", "s3cret", False),  # padding: one shared normalization
])
def test_harness_misconfiguration_is_deterministic_and_refused(
    monkeypatch, url, secret, misconfigured
):
    """The stage() admission refuses a harness that can never accept a dispatch
    BEFORE charging the quota, so a misconfigured deployment does not burn one
    slot per attempt while returning the same 503 forever."""
    import customization_service

    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", url)
    monkeypatch.setenv("LEAF_HARNESS_SECRET", secret)
    assert customization_service._harness_misconfigured() is misconfigured


def test_service_charges_immediately_before_the_harness_call():
    """Pins the placement sol-critic's round-2 finding required: the charge must
    sit AFTER every deterministic refusal and IMMEDIATELY BEFORE the harness
    call, so nothing refused earlier spends a slot."""
    source = (SERVER_DIR / "customization_service.py").read_text(encoding="utf-8")
    charge = source.index("author_quota.enforce(")
    harness = source.index("self._harness_stage(tenant_id, description, change)")
    assert charge < harness
    # Nothing but the assignment sits between them; #4189 added one non-refusing
    # dispatch guard (the budgeted harness call is its else branch), still no refusal.
    call = (
        "author_quota.enforce( tenant_id, tier, authority_session_id=change.authority_session_id, "
        "tool_target=change.tool_target, )"
    )
    chunk = " ".join(source[charge:harness].split())
    assert chunk.startswith(call)
    between = chunk[len(call):]
    assert " ".join(between.split()) in (
        "body =", "if budget_usd is None and credential_grant is None: body ="), between

    for earlier in (
        'raise CustomizationServiceError("invalid_stage_request", 422)',   # mode/description
        'raise CustomizationServiceError("builder_entitlement_missing", 403)',  # tier
        "self._authority().authorize_stage(",                             # role/binding
        # STAGED replay. The literal tracks the call's current shape: slice 12a
        # made `_verify_bound_stage_policy` return the changed paths it already
        # read so `_receipt` can stamp the change class without a second
        # `diff-tree`. The ASSERTION is unchanged -- this replay must still
        # return before the charge. #4189 split the call over lines to add the
        # zero author_cost_usd a budgeted replay reports.
        "return self._receipt(\n                change, changed=changed,",
        'raise CustomizationServiceError("stage_not_available")',         # bad state
        # An unconfigured harness 503s every attempt deterministically, so its
        # guard must also refuse before the charge (source.index finds the
        # hoisted guard in stage(), which precedes _harness_stage's own).
        'raise CustomizationServiceError("customization_harness_unavailable", 503)',
    ):
        assert source.index(earlier) < charge, earlier


# --------------------------------------------------------------------------- #
# admission: the R5 routes
# --------------------------------------------------------------------------- #
def test_no_quota_configured_never_touches_the_counter(monkeypatch, r5_author):
    def explode(*_a, **_k):
        raise AssertionError("counter store must not be touched with no quota")

    monkeypatch.setattr(author_quota, "charge", explode)
    for _ in range(5):
        assert r5_author.call() == {"status": "staged"}
    assert len(r5_author.staged) == 5


def test_attempts_are_admitted_up_to_the_cap_then_refused(monkeypatch, r5_author):
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "2")

    assert r5_author.call() == {"status": "staged"}
    assert r5_author.call() == {"status": "staged"}

    response = r5_author.call()
    assert response.status_code == 429
    body = json.loads(response.body)
    assert body["error"]["error_code"] == "quota_exceeded"
    assert body["quota_kind"] == "daily_author"
    assert (body["limit"], body["used"]) == (2, 2)
    assert body["retryable"] is True
    assert body["degraded_mode"] is False
    # the refused attempt never reached the harness-backed stage path
    assert len(r5_author.staged) == 2


def test_a_refusal_is_logged_with_the_counter_facts(monkeypatch, caplog, r5_author):
    """A refusal must leave a trace an operator can query for.

    Before this, the refusal path logged nothing at all: a refused attempt was
    visible only as an access-log 429. That made "no quota events in the log
    group" evidence of nothing, because the observation could not have come out
    any other way -- it fit the cap working perfectly and the cap refusing every
    attempt equally well.

    INFO, not WARNING: a caller drives this and it is an expected budget state,
    so it must not page anyone. INFO, not DEBUG: deployments run at INFO, so a
    DEBUG line would leave the cap exactly as unobservable as it was.
    """
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "1")
    usage = _load_usage()
    assert r5_author.call(tenant="tenant-a") == {"status": "staged"}

    with caplog.at_level(logging.INFO, logger=author_router._LOG.name):
        response = r5_author.call(
            tenant="tenant-a", key="secret-key", description="secret description",
        )
    assert response.status_code == 429
    body = json.loads(response.body)

    refusals = [r for r in caplog.records
                if r.getMessage().startswith("daily_author_quota_refused:")]
    assert len(refusals) == 1, "exactly one refusal line per refused attempt"
    line = refusals[0].getMessage()
    assert refusals[0].levelno == logging.INFO
    assert "tenant=tenant-a" in line
    # the counter facts agree with the envelope the caller was handed, so the
    # log and the 429 cannot drift into telling two different stories
    assert f"tier={body['tier']}" in line
    assert f"limit={body['limit']}" in line
    assert f"used={body['used']}" in line
    # the UTC counter day the charge was actually keyed on
    assert f"day={usage.author_quota_day()}" in line
    # never free-text from the request
    assert "secret" not in line


def test_an_admitted_attempt_logs_no_refusal(monkeypatch, caplog, r5_author):
    """The token must mean what an operator queries it for. If it were emitted on
    the admitted path too, a count of it would measure traffic, not refusals."""
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "2")
    with caplog.at_level(logging.INFO, logger=author_router._LOG.name):
        assert r5_author.call() == {"status": "staged"}
    assert not [r for r in caplog.records
                if "daily_author_quota_refused:" in r.getMessage()]


def test_the_legacy_path_refusal_is_logged_too(monkeypatch, caplog, legacy_author):
    """Both metered lanes answer through _quota_exceeded_response, so both are
    observable. The auth-off lane meters one shared anonymous budget, and the
    log names that principal rather than the unverified request header."""
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "1")
    assert legacy_author.call(tenant="tenant-a") == {"source": "template"}

    with caplog.at_level(logging.INFO, logger=author_router._LOG.name):
        assert legacy_author.call(tenant="tenant-b").status_code == 429

    refusals = [r.getMessage() for r in caplog.records
                if r.getMessage().startswith("daily_author_quota_refused:")]
    assert len(refusals) == 1
    assert f"tenant={author_router.ANONYMOUS_QUOTA_PRINCIPAL}" in refusals[0]


def test_a_retry_that_reaches_the_harness_counts_again(monkeypatch, r5_author):
    """A change set still in STAGING re-invokes the harness on retry, so counting
    change-set rows instead of attempts would leave one key looping unbounded."""
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "1")
    assert r5_author.call(key="same-key") == {"status": "staged"}
    assert r5_author.call(key="same-key").status_code == 429


def test_a_different_tenant_is_unaffected(monkeypatch, r5_author):
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "1")
    assert r5_author.call(tenant="tenant-a") == {"status": "staged"}
    assert r5_author.call(tenant="tenant-a").status_code == 429
    assert r5_author.call(tenant="tenant-b") == {"status": "staged"}


def test_zero_quota_is_an_authoring_kill_switch(monkeypatch, r5_author):
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "0")
    assert r5_author.call().status_code == 429
    assert r5_author.staged == []


def test_a_request_refused_before_the_charge_never_burns_a_slot(monkeypatch, r5_author):
    """The missing-idempotency-key refusal is decided in the router, before the
    service is even constructed, so the tenant's budget is intact afterwards."""
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "1")
    missing_key = author_router.author(
        author_router.AuthorRequest(description="make a tool"),
        tenant="tenant-a", idempotency_key=None,
    )
    assert missing_key.status_code == 422
    assert r5_author.call() == {"status": "staged"}


def test_store_outage_fails_closed(monkeypatch, r5_author):
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "5")

    def unreachable(*_a, **_k):
        raise author_quota.AuthorQuotaStoreError(
            "author quota counter unavailable: OperationalError")

    monkeypatch.setattr(author_quota, "charge", unreachable)
    response = r5_author.call()
    assert response.status_code == 503
    assert json.loads(response.body)["reason_code"] == "author_quota_unavailable"
    assert r5_author.staged == []


def test_store_outage_response_leaks_no_detail(monkeypatch, r5_author):
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "5")

    def unreachable(*_a, **_k):
        raise author_quota.AuthorQuotaStoreError("postgres://user:secret@host/db is down")

    monkeypatch.setattr(author_quota, "charge", unreachable)
    body = json.loads(r5_author.call().body)
    assert "secret" not in json.dumps(body)
    assert "postgres" not in json.dumps(body)


def test_stage_route_shares_the_same_budget(monkeypatch, allow_memory):
    """/api/author/stage reaches the harness through the same stage(), which is
    where the charge lives, so neither route can bypass it via the other."""
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "1")
    staged = []

    def fake_stage(
        *, tenant, description, mode, idempotency_key,
        authority_session_id=None, authority_turn_id=None,
    ):
        author_quota.enforce(str(tenant), "hosted_starter")
        staged.append(idempotency_key)
        return {"status": "staged"}

    monkeypatch.setattr(author_router.deps, "auth_live", lambda: True)
    monkeypatch.setattr(author_router, "customization_enabled", lambda *_: True)
    monkeypatch.setattr(
        author_router.deps, "stage_author_identity", lambda tenant, *_: tenant
    )
    monkeypatch.setattr(author_router.CustomizationService, "configured",
                        classmethod(lambda cls: SimpleNamespace(stage=fake_stage)))

    request = author_router.StageRequest(
        description="make a tool", mode="build", idempotency_key="request-a")
    assert author_router.stage(request, tenant="tenant-a") == {"status": "staged"}

    refused = author_router.stage(request, tenant="tenant-a")
    assert refused.status_code == 429
    assert json.loads(refused.body)["quota_kind"] == "daily_author"
    assert len(staged) == 1


# --------------------------------------------------------------------------- #
# admission: the legacy (auth-off) path
# --------------------------------------------------------------------------- #
def test_legacy_author_path_is_metered(monkeypatch, legacy_author):
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "1")
    assert legacy_author.call() == {"source": "template"}
    assert legacy_author.call().status_code == 429
    assert len(legacy_author.calls) == 1


def test_auth_off_tenants_share_one_anonymous_budget(monkeypatch, legacy_author):
    """With auth off the tenant id is an unverified request header. Metering it
    per-id would let a caller mint a new id per request and hand itself a fresh
    budget forever, so the open lane shares ONE budget."""
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "1")
    assert legacy_author.call(tenant="tenant-a") == {"source": "template"}
    assert legacy_author.call(tenant="tenant-b").status_code == 429
    assert legacy_author.call(tenant="whatever-i-invent").status_code == 429
    assert len(legacy_author.calls) == 1


def test_legacy_build_denied_tenant_never_burns_a_slot(monkeypatch, legacy_author):
    """_legacy_author refuses a tier without Build deterministically, so charging
    first would let it drain the budget on requests that reach no harness."""
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "1")
    monkeypatch.setattr(author_router.entitlements, "entitlements_for",
                        lambda _tier, *_roles: {"build": False})
    for _ in range(5):
        assert legacy_author.call() == {"source": "template"}  # stub; real one 403s

    monkeypatch.setattr(author_router.entitlements, "entitlements_for",
                        lambda _tier, *_roles: {"build": True})
    assert legacy_author.call() == {"source": "template"}
    assert legacy_author.call().status_code == 429


def test_legacy_unreadable_entitlement_policy_still_charges(monkeypatch, legacy_author):
    """On the money side the safe direction is to count."""
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "1")

    def unreadable(_tier, *_roles):
        raise author_router.entitlements.EntitlementsError("policy unreadable")

    monkeypatch.setattr(author_router.entitlements, "entitlements_for", unreadable)
    assert legacy_author.call() == {"source": "template"}
    assert legacy_author.call().status_code == 429


def test_legacy_unresolvable_tier_still_produces_the_quota_envelope(
    monkeypatch, legacy_author
):
    """The tier is display-only in this envelope, so a tier-resolution failure
    must not turn a 429 into a 500."""
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "0")
    monkeypatch.setattr(author_router.entitlements, "resolve_tier",
                        lambda _t: (_ for _ in ()).throw(RuntimeError("outage")))
    monkeypatch.setattr(author_router.entitlements, "entitlements_for",
                        lambda _tier, *_roles: {"build": True})
    response = legacy_author.call()
    assert response.status_code == 429
    assert json.loads(response.body)["tier"] == "unknown"


# --------------------------------------------------------------------------- #
# frontend contract: both author error paths carry the quota tag
# --------------------------------------------------------------------------- #
def test_both_web_author_error_paths_tag_the_quota():
    """The app's Generate button calls stageAuthorTool, whose errors go through
    customizationError -- so tagging only the legacy authorTool path would leave
    the calm QuotaGate unreachable in the shipped UI."""
    api = (PROJECT_ROOT / "web" / "src" / "api.js").read_text(encoding="utf-8")
    assert "function tagAuthorQuota(" in api
    # One call site per error path: the legacy authorTool client and
    # customizationError (which stageAuthorTool throws through).
    assert "tagAuthorQuota(err, res.status, body)" in api
    assert len(re.findall(r"(?<!function )tagAuthorQuota\(err, ", api)) == 2
    assert re.search(r"function customizationError\([^)]*\)\s*\{(?:[^}]|\}(?!\n\}))*"
                     r"return tagAuthorQuota\(err, status, body\)", api), api[:0]

    panel = (PROJECT_ROOT / "web" / "src" / "components" /
             "AuthorPanel.jsx").read_text(encoding="utf-8")
    assert "e.quotaExceeded" in panel and "<QuotaGate" in panel


def test_exempt_tenant_is_never_charged_or_refused(monkeypatch, allow_memory):
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "1")
    monkeypatch.setenv("LEAF_AUTHOR_QUOTA_EXEMPT_TENANTS", "t-exempt")

    def explode(*_a, **_k):
        raise AssertionError("exempt tenants must bypass quota policy and stores")

    for name in ("durability_required", "usage_policy", "lookup_attempt", "charge"):
        monkeypatch.setattr(author_quota, name, explode)
    for attempt in range(3):
        assert author_quota.enforce(
            "t-exempt", "hosted_starter", now_ts=1785283200.0,
            idempotency_key=f"attempt-{attempt}",
        ) is None
    assert "2026-07-29:t-exempt" not in author_quota._MEMORY_STATE
    assert author_quota._MEMORY_STATE == {}
    assert author_quota._MEMORY_ATTEMPTS == {}


def test_non_exempt_tenant_still_capped_when_list_set(monkeypatch, allow_memory):
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "1")
    monkeypatch.setenv("LEAF_AUTHOR_QUOTA_EXEMPT_TENANTS", "t-exempt")
    assert author_quota.enforce("t-other", "hosted_starter") is None
    with pytest.raises(author_quota.AuthorQuotaExceeded):
        author_quota.enforce("t-other", "hosted_starter")


def test_exemption_list_parsing_is_bounded(monkeypatch):
    for raw in ("", "   "):
        monkeypatch.setenv("LEAF_AUTHOR_QUOTA_EXEMPT_TENANTS", raw)
        assert author_quota.exempt_tenants() == frozenset()
    monkeypatch.setenv("LEAF_AUTHOR_QUOTA_EXEMPT_TENANTS", " a , ,b ")
    assert author_quota.exempt_tenants() == frozenset({"a", "b"})
    tenants = [f"tenant-{index}" for index in range(40)]
    monkeypatch.setenv("LEAF_AUTHOR_QUOTA_EXEMPT_TENANTS", ",".join(tenants))
    assert author_quota.exempt_tenants() == frozenset(tenants[:32])


def test_exemption_absent_keeps_prior_behavior(monkeypatch, allow_memory):
    monkeypatch.delenv("LEAF_AUTHOR_QUOTA_EXEMPT_TENANTS", raising=False)
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "1")
    assert author_quota.exempt_tenants() == frozenset()
    assert author_quota.enforce("t-exempt", "hosted_starter") is None
    with pytest.raises(author_quota.AuthorQuotaExceeded):
        author_quota.enforce("t-exempt", "hosted_starter")


@pytest.mark.parametrize("plan_mode", [True, False])
def test_plan_bound_author_request_needs_no_description(monkeypatch, plan_mode):
    """The harness posts a plan-bound build as {plan_confirmation_id, mode}
    only; the description comes from the approved plan (staging walk
    2026-11-21). Without plan mode a description is still required."""
    staged = []

    def fake_enqueue(**kwargs):
        staged.append(kwargs)
        return {"status": "staged"}

    monkeypatch.setattr(author_router.deps, "auth_live", lambda: True)
    monkeypatch.setattr(author_router, "customization_enabled", lambda *_: True)
    monkeypatch.setattr(author_router.customization_flags, "plan_mode_enabled",
                        lambda _tenant: plan_mode)
    monkeypatch.setattr(author_router.deps, "stage_author_identity",
                        lambda tenant, *_: tenant)
    monkeypatch.setattr(author_router, "_customization_gate", lambda *_: None)
    monkeypatch.setattr(
        author_router.CustomizationService, "configured",
        classmethod(lambda cls: SimpleNamespace(enqueue_stage=fake_enqueue, stage=fake_enqueue)),
    )

    req = author_router.AuthorRequest.model_validate(
        {"plan_confirmation_id": "plan-1", "mode": "build"})
    result = author_router.author(
        req, tenant="tenant-a", idempotency_key="author:k",
        authority_session_id="app-session", authority_turn_id="app-turn",
    )
    if plan_mode:
        assert result == {"status": "staged"}
        assert staged[0]["plan_confirmation_id"] == "plan-1"
        assert staged[0]["description"] == ""
    else:
        assert result.status_code == 422
        assert b"description_required" in result.body
        assert staged == []


# --------------------------------------------------------------------------- #
# F13 (money path): a turn is charged only what it actually spent. Re-homed from
# the retired test_turn_budget / test_studio_trial suites.
# --------------------------------------------------------------------------- #
from decimal import Decimal  # noqa: E402

import studio_trial  # noqa: E402
import turn_runner  # noqa: E402


@pytest.mark.parametrize("outage", [False, True])
def test_quota_refusals_tell_the_turn_meter_the_harness_was_never_called(
        monkeypatch, r5_author, outage):
    monkeypatch.setenv("LEAF_DAILY_AUTHOR_QUOTA", "5" if outage else "0")
    if outage:
        def down(*_a, **_k):
            raise author_quota.AuthorQuotaStoreError("down")
        monkeypatch.setattr(author_quota, "charge", down)
    response = r5_author.call()
    assert response.status_code == (503 if outage else 429)
    assert json.loads(response.body)["harness_not_called"] is True
    assert r5_author.staged == []
    monkeypatch.setattr(deps, "auth_live", lambda: False)
    gate = author_router._customization_gate(5, "tenant-a")
    assert json.loads(gate.body)["harness_not_called"] is True


class _TrialLedger:
    """Records reserve/settle; settle(hold, None) charges the full hold."""

    def __init__(self, reason=None):
        self.reason, self.caps, self.settles = reason, None, []

    def reserve(self, guest_id, *, turn_ref, daily_caps, min_usd):
        self.caps = daily_caps
        if self.reason:
            return SimpleNamespace(reason=self.reason)
        return SimpleNamespace(hold_id="hold-1", amount_usd=Decimal("0.25"))

    def settle(self, hold_id, usage_usd):
        self.settles.append((hold_id, usage_usd))


def _trial_turn(monkeypatch, ledger, start_turn):
    monkeypatch.setenv("LEAF_TRIAL_ANTHROPIC_API_KEY", "test-trial-key")
    monkeypatch.setattr(studio_trial, "_SERVICES", studio_trial.TrialServices(
        ledger=ledger, provision_workspace=None, verify_turnstile=None, start_turn=start_turn,
        read_versions=None, read_drawing=None, turn_context=lambda cfg, b, tier: ("org", None)))
    cfg = studio_trial.TrialConfig(Decimal("1"), Decimal("0.05"), Decimal("20"), Decimal("0.5"),
                                   3, "claude-haiku-5-5", str(uuid4()), "rooftop_demo")
    binding = studio_trial.Binding("guest-1", "proj-1", "draw-1", "sess-1")
    return studio_trial.start_trial_turn(cfg, binding, text="hi", request_id=None, ip_digest="ip")


@pytest.mark.parametrize("reason,error,status", [
    ("daily_cap", None, 429),
    (None, turn_runner.TurnRejected(422, "bad_params", "bad", pre_harness=True), 422),
    (None, turn_runner.TurnRejected(409, "authority_refused", "no", approval_unredeemed=True), 409),
    (None, turn_runner.TurnBusy(), 409),
])
def test_trial_turn_refused_before_the_model_charges_zero(monkeypatch, reason, error, status):
    ledger, calls = _TrialLedger(reason), []

    def start_turn(*_a, **_k):
        calls.append(1)
        raise error

    with pytest.raises(studio_trial.TrialError) as refused:
        _trial_turn(monkeypatch, ledger, start_turn)
    assert refused.value.status_code == status
    assert calls == ([] if reason else [1])
    assert ledger.settles == ([] if reason else [("hold-1", Decimal("0"))])


@pytest.mark.parametrize("usage,stop,charged", [
    ({"total_cost_usd": 0.045}, "error", Decimal("0.045")),     # every tool call failed
    ({"total_cost_usd": 0.045}, "end_turn", Decimal("0.045")),  # every tool call refused
    ({"total_cost_usd": 0.12}, "end_turn", Decimal("0.12")),    # normal successful turn
    ({"total_cost_usd": 0}, "error", Decimal("0")),
    ({}, "error", None),                                         # unknown spend: full hold
])
def test_trial_turn_settles_its_measured_model_cost_once(monkeypatch, usage, stop, charged):
    ledger, terminal = _TrialLedger(), []

    def start_turn(*_a, on_terminal, budget_usd, **_k):
        assert budget_usd == Decimal("0.25")
        terminal.append(on_terminal)
        return "turn-1"

    started = _trial_turn(monkeypatch, ledger, start_turn)
    assert started.hold_usd == Decimal("0.25") and ledger.settles == []
    assert ledger.caps == [("trial_day", Decimal("20")), ("trial_ip:ip", Decimal("0.5"))]
    terminal[0]("turn-1", usage, stop)
    terminal[0]("turn-1", usage, stop)  # a replayed terminal never settles twice
    assert ledger.settles == [("hold-1", charged)]


@pytest.mark.parametrize("stop,charged", [("end_turn", Decimal("0.05")), ("error", Decimal("0"))])
def test_trial_local_mini_sends_no_key_and_charges_a_flat_turn(monkeypatch, stop, charged):
    monkeypatch.setenv("LEAF_TRIAL_PROVIDER", "local_mini")
    monkeypatch.delenv("LEAF_TRIAL_ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(studio_trial, "ensure_local_route", lambda org_id: None)
    ledger, seen = _TrialLedger(), {}

    def start_turn(*_a, on_terminal, credential_grant, budget_usd, **_k):
        seen["grant"], seen["budget"] = credential_grant, budget_usd
        seen["done"] = on_terminal
        return "turn-1"

    monkeypatch.setattr(studio_trial, "_SERVICES", studio_trial.TrialServices(
        ledger=ledger, provision_workspace=None, verify_turnstile=None, start_turn=start_turn,
        read_versions=None, read_drawing=None, turn_context=lambda cfg, b, tier: ("org", None)))
    cfg = studio_trial.TrialConfig(Decimal("1"), Decimal("0.05"), Decimal("20"), Decimal("0.5"),
                                   3, "claude-haiku-5-5", str(uuid4()), "rooftop_demo")
    studio_trial.start_trial_turn(cfg, studio_trial.Binding("guest-1", "proj-1", "draw-1", "sess-1"),
                                  text="hi", request_id=None, ip_digest="ip")
    assert seen["grant"] is None and seen["budget"] is None
    seen["done"]("turn-1", {"total_cost_usd": 0}, stop)
    assert ledger.settles == [("hold-1", charged)]


_GATEWAY_MODEL = "anthropic/claude-haiku-5.5"


def _gateway_turn(monkeypatch, ledger, start_turn, ensure):
    monkeypatch.setenv("LEAF_TRIAL_PROVIDER", " Gateway ")
    monkeypatch.setenv("LEAF_TRIAL_GATEWAY_MODEL", _GATEWAY_MODEL)
    monkeypatch.delenv("LEAF_TRIAL_ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(studio_trial, "ensure_gateway_route", ensure)
    monkeypatch.setattr(studio_trial, "_SERVICES", studio_trial.TrialServices(
        ledger=ledger, provision_workspace=None, verify_turnstile=None, start_turn=start_turn,
        read_versions=None, read_drawing=None, turn_context=lambda cfg, b, tier: ("org", None)))
    cfg = studio_trial.TrialConfig(Decimal("1"), Decimal("0.05"), Decimal("20"), Decimal("0.5"),
                                   3, "claude-haiku-5-5", str(uuid4()), "rooftop_demo")
    studio_trial.start_trial_turn(cfg, studio_trial.Binding("guest-1", "proj-1", "draw-1", "sess-1"),
                                  text="hi", request_id=None, ip_digest="ip")
    return cfg


@pytest.mark.parametrize("usage,charged", [
    ({"total_cost_usd": 0.031}, Decimal("0.031")),
    ({}, None),                                     # unknown spend: full hold
])
def test_trial_gateway_sends_no_key_and_settles_metered_cost(monkeypatch, usage, charged):
    ledger, seen, routes = _TrialLedger(), {}, []

    def start_turn(*_a, on_terminal, credential_grant, budget_usd, **_k):
        seen["grant"], seen["budget"], seen["done"] = credential_grant, budget_usd, on_terminal
        return "turn-1"

    cfg = _gateway_turn(monkeypatch, ledger, start_turn,
                        lambda org_id, model: routes.append((org_id, model)))
    assert seen["grant"] is None and seen["budget"] == Decimal("0.25")
    assert routes == [(cfg.org_id, _GATEWAY_MODEL)]
    seen["done"]("turn-1", usage, "end_turn")
    seen["done"]("turn-1", usage, "end_turn")  # a replayed terminal never settles twice
    assert ledger.settles == [("hold-1", charged)]


@pytest.mark.parametrize("usage,charged", [
    ({"total_cost_usd": 0.02, "usage_incomplete": True}, None),    # partial meter: full hold
    ({"total_cost_usd": 0.02, "cost_source": "unknown"}, None),
    ({"total_cost_usd": 0.02, "cost_source": "provider", "usage_incomplete": False}, Decimal("0.02")),
])
def test_trial_gateway_partial_metering_settles_the_full_hold(monkeypatch, usage, charged):
    ledger, seen = _TrialLedger(), {}

    def start_turn(*_a, on_terminal, **_k):
        seen["done"] = on_terminal
        return "turn-1"

    _gateway_turn(monkeypatch, ledger, start_turn, lambda org_id, model: None)
    seen["done"]("turn-1", usage, "end_turn")
    assert ledger.settles == [("hold-1", charged)]


def test_trial_gateway_turns_off_guest_authoring(monkeypatch):
    monkeypatch.setenv("LEAF_TRIAL_AUTHORING_SANDBOX", "e2b")
    monkeypatch.setenv("LEAF_TRIAL_PROVIDER", "gateway")
    assert studio_trial.guest_authoring_allowed() is False
    monkeypatch.setenv("LEAF_TRIAL_PROVIDER", "")
    assert studio_trial.guest_authoring_allowed() is True


def test_trial_gateway_route_refusal_is_uncharged(monkeypatch):
    ledger, calls = _TrialLedger(), []

    def refuse(org_id, model):
        raise studio_trial.TrialError(503, "trial_unavailable",
                                      "the free trial model is unavailable; try again",
                                      retryable=True)

    def start_turn(*_a, **_k):
        calls.append(1)
        return "turn-1"

    with pytest.raises(studio_trial.TrialError) as refused:
        _gateway_turn(monkeypatch, ledger, start_turn, refuse)
    assert refused.value.status_code == 503
    assert calls == [] and ledger.caps is None and ledger.settles == []


@pytest.mark.parametrize("model", ["", "claude-haiku-5-5", "anthropic/../x", "a/" + "b" * 198])
def test_trial_gateway_model_must_be_set_and_valid(monkeypatch, model):
    monkeypatch.setenv("LEAF_TRIAL_GATEWAY_MODEL", model)
    with pytest.raises(studio_trial.TrialError) as refused:
        studio_trial.trial_gateway_model()
    assert refused.value.status_code == 503


def test_ensure_gateway_route_puts_the_server_preset(monkeypatch):
    import requests

    org, calls = str(uuid4()), []
    reply = {"choice": "gateway"}

    class _Resp:
        status_code = 200

        def json(self):
            return reply

    def put(url, *, json, headers, timeout):
        calls.append((url, json))
        return _Resp()

    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://harness.test/")
    monkeypatch.setattr(requests, "put", put)
    monkeypatch.setattr(studio_trial, "_gateway_route_ok_until", {})
    studio_trial.ensure_gateway_route(org, _GATEWAY_MODEL)
    assert len(calls) == 1
    assert calls[0][0] == f"http://harness.test/model-route/{org}"
    assert calls[0][1] == {"choice": "gateway", "preset": "openrouter", "model": _GATEWAY_MODEL}

    monkeypatch.setattr(studio_trial, "_gateway_route_ok_until", {})
    reply = {"choice": "claude"}
    with pytest.raises(studio_trial.TrialError) as refused:
        studio_trial.ensure_gateway_route(org, _GATEWAY_MODEL)
    assert refused.value.status_code == 503


def test_trial_provider_unknown_value_fails_closed(monkeypatch):
    monkeypatch.setenv("LEAF_TRIAL_PROVIDER", "other")
    with pytest.raises(studio_trial.TrialError) as refused:
        studio_trial.trial_provider()
    assert refused.value.status_code == 503


class _HarnessFailure:
    """A harness /author/stage error response, as requests returns it."""

    def __init__(self, status_code, body):
        self.status_code, self._body = status_code, body

    def json(self):
        return self._body

    def raise_for_status(self):
        import requests
        raise requests.HTTPError(f"{self.status_code}", response=self)


def test_provider_branch_usage_survives_refusal_and_ledger_failure(monkeypatch, caplog, tmp_path):
    import agent_ledger
    import customization_service as service

    ledger = tmp_path / "usage.jsonl"
    append = agent_ledger.append
    monkeypatch.setattr(agent_ledger, "append", lambda row: append(row, path=ledger))
    change = SimpleNamespace(change_set_id=str(uuid4()))
    body = {"openai_author_turns": [{"input_tokens": 11, "output_tokens": 3},
                                    {"input_tokens": 17, "output_tokens": 5}]}
    service._record_provider_author_turns("tenant-a", change, body, failed=True)
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert [(r["provider"], r["model"], r["tokens_in"], r["tokens_out"], r["stop_reason"])
            for r in rows] == [("openai", "gpt-5", 11, 3, "error"), ("openai", "gpt-5", 17, 5, "error")]
    assert "author_spend_unknown" not in body
    import api_prices
    preset, model = "openrouter", "openai/gpt-5"
    for cost in (0.0123, None):
        step = dict(provider="gateway", gateway_preset=preset, model=model, input_tokens=19,
                    output_tokens=4, cache_read_input_tokens=2, total_cost_usd=cost,
                    cost_source="provider" if cost else "unknown")
        result = {"provider_author_turns": [step]}
        service._record_provider_author_turns("tenant-a", change, result, failed=False)
        row = json.loads(ledger.read_text().splitlines()[-1])
        assert (row["provider"], row["gateway_preset"], row["model"]) == ("gateway", preset, model)
        priced = api_prices.estimate_turn_cost(row)
        assert priced["cost_usd"] == ("0.012300000" if cost else None)
        assert priced["unmetered"] is (cost is None)
        assert result.get("author_spend_unknown", False) is (cost is None)
    from datetime import datetime, timezone, timedelta
    from api_cost_meter import summarize_cost

    # Both attempts start at step 1. Re-delivery of the second receipt is free.
    attempts = [dict(provider="gateway", gateway_preset="openrouter", model="openai/gpt-5",
                     input_tokens=19, output_tokens=4, cache_read_input_tokens=2,
                     provider_request_id=f"{uuid4().hex}-1", total_cost_usd=cost,
                     cost_source="provider") for cost in (0.0123, 0.0045)]
    for receipt in (attempts[0], attempts[1], attempts[1]):
        service._record_provider_author_turns("tenant-a", change, {"provider_author_turns": [receipt]},
                                              failed=receipt is attempts[0])
    rows = [json.loads(line) for line in ledger.read_text().splitlines()[-3:]]
    summary = summarize_cost(rows, now=datetime.now(timezone.utc) + timedelta(seconds=1),
                             recent_limit=3, truncated=False)
    assert summary["all_time"]["turns"] == 2
    assert summary["all_time"]["observed_usd"] == "0.016800000"
    monkeypatch.setattr(agent_ledger, "append", lambda row: append(row, path=tmp_path))
    service._record_provider_author_turns("tenant-a", change, body, failed=False)
    assert body["author_spend_unknown"] is True
    assert "Branch author usage unavailable" in caplog.text


@pytest.mark.parametrize("status,body,charged", [
    (422, {"error": {"code": "author_token_limit_exceeded", "message": "This build exceeded its token limit."},
           "author_cost_usd": 0.15}, 0.15),
    (409, {"errorCode": "provider_spend_cap_unconfigured", "message": "Provider spend cap not configured.",
           "author_cost_usd": 0}, 0.0),
    (400, {"error": {"message": "Gateway tool building is staging-only"}, "author_cost_usd": 0}, 0.0),
    (400, {"error": {"message": "OpenAI tool building is staging-only private"}, "author_cost_usd": 0}, 0.0),
    # Post-model tool-name / CONTRACT refusal with no figure: spend unknown, so the
    # turn meter charges the held sub-budget (never $0).
    (422, {"error": {"message": "V-name: tool name must be x", "diagnostics": []}}, None),
    (500, {"error": {"message": "internal error: Error"}}, None),
    (409, {"error": {"message": "x", "diagnostics": []}, "author_spend_unknown": True}, None),
    # The harness's metered figure always wins, including its explicit pre-model 0.
    (422, {"error": {"message": "authored tool failed CONTRACT section 2 validation",
                     "diagnostics": []}, "author_cost_usd": 0.031}, 0.031),
    (422, {"error": {"message": "budget_usd is only supported for studio authoring",
                     "diagnostics": []}, "author_cost_usd": 0}, 0.0),
    # A positively pre-model quota refusal settles at $0.
    (429, {"errorCode": "llm_quota_exhausted", "message": "busy", "retry_after_s": 5}, 0.0),
])
def test_failed_budgeted_stage_is_never_zero_charged_without_pre_model_proof(
        monkeypatch, status, body, charged):
    import requests
    import customization_service
    from customization_service import CustomizationService, CustomizationServiceError

    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://harness.invalid")
    monkeypatch.setenv("LEAF_HARNESS_SECRET", "test-secret")
    monkeypatch.setattr(deps, "active_stage_author_subject", lambda *_a: "subject-1")
    monkeypatch.setattr(requests, "post", lambda *_a, **_k: _HarnessFailure(status, body))
    change = SimpleNamespace(
        tenant_id="tenant-a", authority_session_id="sess-1", authority_turn_id="turn-1",
        author_subject="subject-1", tool_target=None, change_kind="revise", plan_json=None,
        request_description="draw a box", request_fingerprint="fp", target_tool_name=None,
        base_commit="a" * 40, change_set_id=str(uuid4()), desired_platform_release="r1",
        workspace_contract_digest="d" * 64, idempotency_key="idem-1", stage_attempt=1)
    with pytest.raises(CustomizationServiceError) as failed:
        CustomizationService._harness_stage(
            None, "tenant-a", "draw a box", change, budget_usd=Decimal("0.25"))
    assert customization_service._finite_cost(
        getattr(failed.value, "author_cost_usd", None)) == charged
    wire = json.loads(author_router._customization_error(failed.value).body)
    assert wire.get("author_cost_usd") == charged
    if body.get("errorCode") == "provider_spend_cap_unconfigured":
        assert "Provider spend cap not configured." in json.dumps(wire)
    if body.get("error", {}).get("code") == "author_token_limit_exceeded":
        assert failed.value.status_code == 422
        assert "This build exceeded its token limit." in json.dumps(wire)
        assert "llm_quota_exhausted" not in json.dumps(wire)
    if "staging-only" in body.get("error", {}).get("message", ""):
        assert ("staging-only" in json.dumps(wire)) == ("private" not in body["error"]["message"])


@pytest.mark.parametrize("body", [
    {"error": {"message": "tenant repository busy", "code": "tenant_repo_busy"}, "author_cost_usd": 0},
    {"error": {"message": "tenant repository busy", "code": "tenant_repo_busy"}},
])
def test_tenant_repo_busy_is_a_zero_charge_retryable_refusal(monkeypatch, body):
    """2026-12-11: a duplicate author job's lease-held failure (taken before any model
    step) must settle at $0, read as busy and retryable, never as a terminal job failure."""
    import requests
    from customization_service import CustomizationService, CustomizationServiceError

    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://harness.invalid")
    monkeypatch.setenv("LEAF_HARNESS_SECRET", "test-secret")
    monkeypatch.setattr(deps, "active_stage_author_subject", lambda *_a: "subject-1")
    monkeypatch.setattr(requests, "post", lambda *_a, **_k: _HarnessFailure(409, body))
    change = SimpleNamespace(
        tenant_id="tenant-a", authority_session_id="sess-1", authority_turn_id="turn-1",
        author_subject="subject-1", tool_target=None, change_kind="create", plan_json=None,
        request_description="draw a box", request_fingerprint="fp", target_tool_name=None,
        base_commit="a" * 40, change_set_id=str(uuid4()), desired_platform_release="r1",
        workspace_contract_digest="d" * 64, idempotency_key="idem-1", stage_attempt=1)
    with pytest.raises(CustomizationServiceError) as busy:
        CustomizationService._harness_stage(
            None, "tenant-a", "draw a box", change, budget_usd=Decimal("0.25"))
    assert busy.value.code == "customization_tenant_repo_busy"
    wire = json.loads(author_router._customization_error(busy.value).body)
    assert wire["author_cost_usd"] == 0.0
    assert wire["error"]["retryable"] is True
    assert wire["error"]["message"].startswith("Build failed: the tool repository is busy")


def test_local_model_offline_reports_safe_reason_only_for_typed_failure():
    from customization_service import CustomizationService

    failure = CustomizationService._harness_job_failure
    body = {"errorCode": "local_model_unavailable", "message": "private upstream details"}
    assert failure(_HarnessFailure(503, body)) == (
        True, "The local model went offline. Retry the same request when it is back online.")
    assert failure(_HarnessFailure(500, body)) == (True, None)
    assert failure(_HarnessFailure(503, {"message": body["message"]})) == (True, None)


# --------------------------------------------------------------------------- #
# F126 (money and data integrity): the guest-to-account trial claim and the free
# allowance. Compact re-homing of the retired test_studio_trial_claim /
# test_free_allowance invariants; the real ledger runs against a scripted cursor.
# --------------------------------------------------------------------------- #
GUEST = "guest-0123456789abcdef"
ORG_A, ORG_B = str(uuid4()), str(uuid4())
CLAIMED_PROJECT = str(uuid4())


class _ScriptedCursor:
    def __init__(self, conn):
        self.conn, self.out, self.rowcount = conn, None, 1

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, sql, _params=()):
        self.conn.statements.append(sql)
        self.out = self.conn.respond(sql)
        if sql.lstrip().startswith("UPDATE"):
            self.rowcount = self.conn.update_rowcount
        return self

    def fetchone(self):
        return self.out

    def fetchall(self):
        return self.out


class _ScriptedConn:
    """A psycopg-shaped connection: it is its own transaction and cursor context."""

    def __init__(self, respond, update_rowcount=1):
        self.respond, self.update_rowcount, self.statements = respond, update_rowcount, []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def transaction(self):
        return self

    def cursor(self, **_kw):
        return _ScriptedCursor(self)

    def writes(self):
        return [s for s in self.statements if s.lstrip().startswith(("INSERT", "UPDATE", "DELETE"))]


def _claim_ledger(monkeypatch, claimed_by=None, tools=None, update_rowcount=1):
    guest = {"guest_id": GUEST, "expires_at": None, "claimed_by_org_id": claimed_by,
             "claimed_at": "t" if claimed_by else None,
             "claimed_project_id": CLAIMED_PROJECT if claimed_by else None,
             "claimed_versions_copied": 3 if claimed_by else 0, "expired": False}
    binding = {"guest_id": GUEST, "project_id": str(uuid4()), "drawing_id": "rooftop_demo",
               "session_id": "s-1"}

    def respond(sql):
        if "FROM studio_guests" in sql:
            return guest
        if "FROM studio_guest_projects" in sql:
            return binding
        if "FROM projects WHERE org_id" in sql:
            return {"name": "Kept project"}
        if "INSERT INTO projects" in sql:
            return {"project_id": "new"}
        if "FROM built_tools" in sql:
            return tools or []
        return None

    conn = _ScriptedConn(respond, update_rowcount)
    return studio_trial.PostgresTrialLedger(connect=lambda: conn), conn


def _trial_cfg(org_id=None):
    return studio_trial.TrialConfig(Decimal("1"), Decimal("0.05"), Decimal("20"), Decimal("0.5"),
                                    3, "claude-haiku-5-5", org_id or str(uuid4()), "rooftop_demo")


def test_trial_claim_replay_is_a_no_op_and_another_org_cannot_take_it(monkeypatch):
    ledger, conn = _claim_ledger(monkeypatch, claimed_by=ORG_A)
    replay = ledger.claim(_trial_cfg(), GUEST, org_id=ORG_A, binding_id=None, project_name=None)
    assert (replay.already_claimed, replay.project_id, replay.versions_copied) == (
        True, CLAIMED_PROJECT, 3)
    assert conn.writes() == []

    ledger, conn = _claim_ledger(monkeypatch, claimed_by=ORG_A)
    with pytest.raises(studio_trial.TrialError) as refused:
        ledger.claim(_trial_cfg(), GUEST, org_id=ORG_B, binding_id=None, project_name=None)
    assert (refused.value.status_code, refused.value.code) == (409, "trial_already_claimed")
    assert ORG_A not in refused.value.message and CLAIMED_PROJECT not in refused.value.message
    assert conn.writes() == []


@pytest.mark.parametrize("rowcount,outcome", [(1, "claimed"), (0, "trial_claim_conflict")])
def test_trial_claim_marks_the_guest_exactly_once_or_conflicts(monkeypatch, rowcount, outcome):
    monkeypatch.setattr(studio_trial, "copy_trial_workspace_to_org",
                        lambda *_a, **_k: ("proj-1", "Free trial project", 2, "draw-1"))
    ledger, conn = _claim_ledger(monkeypatch, update_rowcount=rowcount)
    call = lambda: ledger.claim(_trial_cfg(), GUEST, org_id=ORG_A, binding_id=None,  # noqa: E731
                                project_name=None)
    if outcome == "claimed":
        assert call().already_claimed is False
    else:
        with pytest.raises(studio_trial.TrialError) as lost:
            call()
        assert (lost.value.status_code, lost.value.code, lost.value.retryable) == (
            409, outcome, True)
    # The mark is conditional on the guest still being unclaimed (the double-claim guard).
    marks = [s for s in conn.writes() if s.startswith("UPDATE studio_guests")]
    assert len(marks) == 1 and "claimed_at IS NULL" in marks[0]


def test_trial_claim_over_the_plugin_bound_is_refused_and_never_marks_the_guest(monkeypatch):
    import platform_link

    monkeypatch.setattr(platform_link, "platform_store", lambda: SimpleNamespace())
    monkeypatch.setattr(studio_trial, "publish_claimed_drawing", lambda *_a, **_k: "draw-1")
    tools = [{"tool_id": uuid4()}] * (studio_trial.MAX_CLAIM_TOOLS + 1)
    ledger, conn = _claim_ledger(monkeypatch, tools=tools)
    with pytest.raises(studio_trial.TrialError) as refused:
        ledger.claim(_trial_cfg(), GUEST, org_id=ORG_A, binding_id=None, project_name=None)
    assert (refused.value.status_code, refused.value.code) == (409, "trial_claim_too_large")
    assert not any(s.startswith("UPDATE studio_guests") for s in conn.writes())


class _ClaimSeam:
    def __init__(self, fail_close=False, already=False):
        self.fail_close, self.already = fail_close, already
        self.claims, self.closes, self.bootstraps = [], [], []

    def claim(self, cfg, guest_id, **kw):
        self.claims.append((guest_id, kw["org_id"]))
        return studio_trial.ClaimResult(guest_id, self.already, "proj-1", "Free trial project",
                                        "draw-1", 2)

    def close_open_hold(self, guest_id):
        self.closes.append(guest_id)
        if self.fail_close:
            raise RuntimeError("db down")
        return 1


@pytest.mark.parametrize("fail_close,already", [(False, False), (False, True), (True, False)])
def test_claim_never_returns_ok_while_a_hold_is_open_and_never_claims_the_service_org(
        monkeypatch, fail_close, already):
    import time

    monkeypatch.setenv("LEAF_TRIAL_COOKIE_SECRET", "claim-test-secret")
    seam = _ClaimSeam(fail_close, already)
    monkeypatch.setattr(studio_trial, "_SERVICES", studio_trial.TrialServices(
        ledger=seam, provision_workspace=None, verify_turnstile=None, start_turn=None,
        read_versions=None, read_drawing=None,
        ensure_drawing=lambda org_id, drawing_id: seam.bootstraps.append(org_id)))
    cfg = _trial_cfg()
    token = studio_trial.sign_cookie(GUEST, int(time.time()) + 600)

    with pytest.raises(studio_trial.TrialError) as service_org:
        studio_trial.claim_trial(cfg, token, org_id=cfg.org_id, binding_id=None, project_name=None)
    assert service_org.value.status_code == 403 and seam.claims == []
    for bad in (None, "", token[:-1] + ("0" if token[-1] != "0" else "1")):
        with pytest.raises(studio_trial.TrialError) as unauth:
            studio_trial.claim_trial(cfg, bad, org_id=ORG_A, binding_id=None, project_name=None)
        assert unauth.value.status_code == 401
    assert seam.claims == []

    if fail_close:
        with pytest.raises(studio_trial.TrialError) as retry:
            studio_trial.claim_trial(cfg, token, org_id=ORG_A, binding_id=None, project_name=None)
        assert (retry.value.status_code, retry.value.retryable) == (503, True)
    else:
        result = studio_trial.claim_trial(cfg, token, org_id=ORG_A, binding_id=None,
                                          project_name=None)
        assert result.already_claimed is already
    assert seam.closes == [GUEST]
    # A replay never re-bootstraps the drawing; a failed close never reaches it.
    assert seam.bootstraps == ([ORG_A] if not (fail_close or already) else [])


@pytest.mark.parametrize("value", [-1, True, 1.5, "3", None])
def test_free_allowance_limit_fails_closed_unless_a_non_negative_integer(tmp_path, value):
    import free_allowance

    book = tmp_path / "pricebook.json"
    book.write_text(json.dumps({"plans": {"free": {"runs_per_month": value}}}))
    with pytest.raises(free_allowance.AllowanceConfigError):
        free_allowance.load_monthly_limit(book)
    book = tmp_path / "missing.json"
    with pytest.raises(free_allowance.AllowanceConfigError):
        free_allowance.load_monthly_limit(book)


def test_free_allowance_accepts_zero_and_is_dark_unless_enforced(tmp_path):
    import free_allowance

    book = tmp_path / "pricebook.json"
    book.write_text(json.dumps({"plans": {"free": {"runs_per_month": 0}}}))
    assert free_allowance.load_monthly_limit(book) == 0
    assert free_allowance.enforcement_enabled({}) is False
    assert free_allowance.enforcement_enabled({"LEAF_FREE_ALLOWANCE_ENFORCE": "1"}) is True


# --------------------------------------------------------------------------- #
# F168 (money): the per-turn USD budget clamp (LEAF_TURN_BUDGET_MAX_USD must never
# widen) and the spend-cap decision shape. Restored from the retired
# test_turn_budget and test_quota_shape (git show 487d3726^).
# --------------------------------------------------------------------------- #
from typing import Any, Dict, List  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from routers import sessions as sessions_router  # noqa: E402

ENV = "LEAF_TURN_BUDGET_MAX_USD"


def test_clamp_honours_env_max_and_never_widens_on_bad_env(monkeypatch):
    monkeypatch.setenv(ENV, "0.5")
    assert turn_runner.clamp_turn_budget(2.0) == Decimal("0.5")
    assert turn_runner.clamp_turn_budget(0.1) == Decimal("0.1")
    for bad in ("abc", "-1", "0", "inf", "nan", " "):
        monkeypatch.setenv(ENV, bad)
        assert turn_runner.turn_budget_max_usd() == turn_runner.TURN_BUDGET_MAX_USD_DEFAULT
        assert turn_runner.clamp_turn_budget(50) == Decimal("1.00")


def _client(monkeypatch, calls: List[Dict[str, Any]]) -> TestClient:
    tenant = deps.TenantContext("org-budget", org_id="org-budget", subject="auth0|u", tier="hosted_pro")
    monkeypatch.setattr(sessions_router, "is_demo_context", lambda _t: False)
    monkeypatch.setattr(
        sessions_router, "_require_owned_session",
        lambda sid, _t, _w=False: {"session_id": sid, "tenant_id": "org-budget", "drawing_id": "dwg-1",
                                   "project_id": None, "org_id": None},
    )
    monkeypatch.setattr(sessions_router.drawing_access, "standalone_drawing_readable", lambda *_a, **_k: True)
    monkeypatch.setattr(sessions_router.entitlements, "resolve_tier", lambda _t: "hosted_pro")
    monkeypatch.setattr(sessions_router.entitlements, "resolve_roles", lambda _t: ((), False))
    monkeypatch.setattr(sessions_router.entitlements, "entitlements_for", lambda *_a, **_k: {"converse": True})
    monkeypatch.setattr(sessions_router.request_journal, "enabled", lambda: False)

    def fake_start_turn(tenant_id, session_id, **kwargs):
        calls.append(kwargs)
        return "turn-1"

    monkeypatch.setattr(sessions_router.turn_runner, "start_turn", fake_start_turn)
    app = FastAPI()
    app.include_router(sessions_router.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: tenant
    return TestClient(app)


@pytest.mark.parametrize("bad", [0, -1, "abc", "0.5", True, None, {"usd": 1}, [1]])
def test_route_invalid_budget_is_422(monkeypatch, bad):
    calls: List[Dict[str, Any]] = []
    client = _client(monkeypatch, calls)
    r = client.post("/api/sessions/s1/messages", json={"text": "hi", "budget_usd": bad})
    assert r.status_code == 422, r.text
    assert calls == []


def test_check_cap_over_cap_decision_propagates_quota_kind_spend():
    usage = _load_usage()
    decision = usage.check_cap("acme", est_cost=0.01, cap=0.05, spent=0.05)
    assert decision["ok"] is False
    assert decision["quota_kind"] == "spend"
    assert decision["error"]["quota_kind"] == "spend"


# --------------------------------------------------------------------------- #
# Studio Lite free AI grant (money): the 402 contract on the turn route, and
# author calls spending Leaf money only inside the authority turn's grant hold
# --------------------------------------------------------------------------- #
from contextlib import nullcontext  # noqa: E402

import studio_paid_turns  # noqa: E402

FREE_GRANT_KEY = "sk-or-v1-" + "f" * 48


@pytest.mark.parametrize("status,code,retryable,extra", [
    (402, "ai_free_credit_used", False, {"granted_usd": 1.0, "connect_ai_required": True}),
    (503, "INTERNAL", True, {}),
    (409, "turn_in_progress", True, {}),
])
def test_free_grant_turn_refusals_reach_the_client_as_contracted(status, code, retryable, extra):
    exc = turn_runner.TurnRejected(status, code, "refused", extra=extra, pre_harness=True,
                                   retryable=retryable)
    response = sessions_router._turn_rejected_response(exc)
    assert response.status_code == status
    body = json.loads(response.body)
    assert body["error"]["error_code"] == code
    assert body["error"]["retryable"] is retryable
    for key, value in extra.items():
        assert body[key] == value
    assert status != 429


@pytest.fixture
def free_grant_gate(monkeypatch):
    from routers import author as author_router

    state = {"free_org": True, "held": None, "exhausted": False, "open": False,
             "fail": False}
    for name, value in {"LEAF_AUTH_LIVE": "1", "LEAF_STUDIO_FREE_GRANT_ENABLED": "1",
                        "LEAF_STUDIO_FREE_GRANT_DAILY_USD": "25",
                        "LEAF_STUDIO_PROVIDER_MAX_USD": "0.5",
                        "LEAF_STUDIO_FREE_GRANT_OPENROUTER_SECRET_ID": "leaf-staging/k"}.items():
        monkeypatch.setenv(name, value)

    def connection():
        if state["fail"]:
            raise RuntimeError("database unreachable")
        return nullcontext(object())

    monkeypatch.setattr(studio_paid_turns.platform_link, "platform_db",
                        lambda: SimpleNamespace(connection=connection))
    monkeypatch.setattr(studio_paid_turns, "_free_grant_org", lambda _c, _o: state["free_org"])
    monkeypatch.setattr(studio_paid_turns, "_open_grant_hold", lambda _c, _o, _t: state["held"])
    monkeypatch.setattr(studio_paid_turns, "_any_open_grant_hold", lambda _c, _o: state["open"])
    monkeypatch.setitem(sys.modules, "leaf_platform", SimpleNamespace(
        studio_free_grants=SimpleNamespace(budget_summary=lambda _c, _o: {
            "exhausted": state["exhausted"], "granted_usd": Decimal("1.000000")}),
        studio_stripe=SimpleNamespace(load_secret=lambda _id: FREE_GRANT_KEY)))
    import broker_client

    monkeypatch.setattr(broker_client, "openrouter_gateway_headers",
                        lambda _org: {"X-Leaf-Gateway-Key": "own"})
    tenant = deps.TenantContext(str(uuid4()), subject="auth0|member", authority_resolved=True)
    return state, tenant, author_router._free_grant_author_gate


def test_free_grant_author_budget_never_exceeds_the_turn_hold(free_grant_gate):
    state, tenant, gate = free_grant_gate
    state["held"] = Decimal("0.4")
    assert gate(tenant, "s1", "t1", None) == Decimal("0.4")  # synchronous, capped
    assert gate(tenant, "s1", "t1", Decimal("1")) == Decimal("0.4")
    assert gate(tenant, "s1", "t1", Decimal("0.1")) == Decimal("0.1")
    headers = studio_paid_turns.author_gateway_headers(str(tenant), "s1", "t1")
    assert headers == {"X-Leaf-Gateway-Key": FREE_GRANT_KEY}
    # No hold for this turn: no platform key, the org's own header path.
    state["held"] = None
    assert gate(tenant, "s1", "t1", None) is None
    assert studio_paid_turns.author_gateway_headers(str(tenant), "s1", "t1") == {
        "X-Leaf-Gateway-Key": "own"}


def test_free_grant_author_answers_402_only_when_used_up_with_no_open_hold(free_grant_gate):
    state, tenant, gate = free_grant_gate
    state["exhausted"] = True
    refused = gate(tenant, None, None, None)
    assert refused.status_code == 402
    body = json.loads(refused.body)
    assert body["error"]["error_code"] == "ai_free_credit_used"
    assert body["error"]["retryable"] is False
    assert body["granted_usd"] == 1.0 and body["connect_ai_required"] is True
    state["open"] = True  # a hold is open: never send the user to connect their AI yet
    assert gate(tenant, None, None, None) is None
    state["open"] = False
    state["free_org"] = False  # paid or own key: no grant gate at all
    assert gate(tenant, None, None, Decimal("0.3")) == Decimal("0.3")
    state["free_org"] = True
    state["fail"] = True
    unavailable = gate(tenant, None, None, None)
    assert unavailable.status_code == 503
    assert json.loads(unavailable.body)["error"]["retryable"] is True


def test_free_grant_author_gate_is_inert_when_disabled(free_grant_gate, monkeypatch):
    state, tenant, gate = free_grant_gate
    state["exhausted"] = True
    state["fail"] = True
    monkeypatch.delenv("LEAF_STUDIO_FREE_GRANT_ENABLED")
    assert gate(tenant, "s1", "t1", None) is None
    assert studio_paid_turns.author_gateway_headers(str(tenant), "s1", "t1") == {
        "X-Leaf-Gateway-Key": "own"}
