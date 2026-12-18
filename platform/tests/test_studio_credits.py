"""Studio credits ledger core (P4-S1). Money path: Decimal only, fail closed.

The validation tests need no database. The PostgreSQL tests share the session
database the conftest migrates and skip without DATABASE_URL like their
neighbours (through ``make_org``); CI runs them for real. Nothing is truncated,
so every test scopes its principals, turn references and cap keys with a fresh
tag and asserts only on rows carrying it.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from decimal import Decimal
from types import SimpleNamespace
import threading
import uuid

import pytest
from psycopg import pq
from psycopg.errors import SerializationFailure

from leaf_platform import studio_credits as credits


TRIAL = Decimal("0.25")
D = Decimal


def guest():
    return credits.Principal("guest", f"g-{uuid.uuid4().hex}")


def one(conn, sql, params=()):
    row = conn.execute(sql, params).fetchone()
    conn.commit()
    return row


class Ledger:
    """Per-test namespace: ``ref`` and ``cap`` names carry the test's tag."""

    def __init__(self, connect):
        self.connect = connect
        self.tag = uuid.uuid4().hex[:12]
        self.conn = connect()

    def ref(self, name):
        return f"{self.tag}-{name}"

    def cap(self, name):
        return f"{self.tag}/{name}"

    def counters(self):
        rows = self.conn.execute(
            "SELECT counter_key, value FROM studio_credit_counters "
            "WHERE namespace = %s AND counter_key LIKE %s",
            (credits.COUNTER_NAMESPACE, f"%:{self.tag}/%"),
        ).fetchall()
        self.conn.commit()
        # Stored keys are "<UTC day>:<caller key>".
        prefix = f"{self.tag}/"
        return {row["counter_key"].split(":", 1)[1][len(prefix):]: row["value"] for row in rows}


@pytest.fixture
def ledger(make_org):
    """``make_org`` skips without DATABASE_URL; the session fixture migrated the DB."""
    import psycopg
    from psycopg.rows import dict_row

    from leaf_platform import db

    url = db.get_database_url()
    opened = []

    def connect():
        connection = psycopg.connect(url, row_factory=dict_row)
        opened.append(connection)
        return connection

    try:
        yield Ledger(connect)
    finally:
        for connection in opened:
            connection.close()


# --------------------------------------------------------------------------- #
# Validation precedes database access (conn=None proves no query ran)
# --------------------------------------------------------------------------- #
def test_money_inputs_refuse_float_int_nan_and_rounding():
    principal = guest()
    for bad in (0.05, 1, True, "0.05", None, D("NaN"), D("sNaN"), D("Infinity"),
                D("-0.01"), D("0.0000001"), D("1000000")):
        with pytest.raises(ValueError, match="min_usd"):
            credits.reserve(None, principal, turn_ref="t", min_usd=bad)
        with pytest.raises(ValueError, match="limit_usd"):
            credits.reserve(None, principal, turn_ref="t", daily_caps=[("trial_day", bad)])
        with pytest.raises(ValueError, match="granted_usd"):
            credits.ensure_account(None, principal, granted_usd=bad)
    for bad in (0.1, 1, True, "0.1", D("NaN"), D("Infinity"), D("-0.000001"), D("1000000")):
        with pytest.raises(ValueError, match="usage_usd"):
            credits.settle(None, uuid.uuid4(), usage_usd=bad)
    with pytest.raises(ValueError, match="min_usd"):
        credits.reserve(None, principal, turn_ref="t", min_usd=D("0"))


def test_identity_inputs_fail_closed():
    for kind, ident in (("user", "x"), ("guest", ""), ("guest", " x"), ("org", "a\nb"),
                        ("guest", "x" * 201), ("guest", 7)):
        with pytest.raises(ValueError, match="principal"):
            credits.Principal(kind, ident)
    principal = guest()
    for ref in ("", " t", "t\x00", "t" * 201, None):
        with pytest.raises(ValueError, match="turn_ref"):
            credits.reserve(None, principal, turn_ref=ref)
    for caps in ("trial_day", [("trial_day",)], [("", D("1"))],
                 [("k", D("1")), ("k", D("2"))]):
        with pytest.raises(ValueError, match=r"daily.cap"):
            credits.reserve(None, principal, turn_ref="t", daily_caps=caps)
    for payer in ("leaf_usage", "byok", "stripe"):
        with pytest.raises(ValueError, match="payer|leaf_trial"):
            credits.reserve(None, principal, turn_ref="t", payer=payer)
    with pytest.raises(ValueError, match="leaf_trial"):
        credits.reserve(None, credits.Principal("org", "o-1"), turn_ref="t", payer="leaf_trial")
    with pytest.raises(ValueError, match="hold_id"):
        credits.settle(None, "not-a-uuid", usage_usd=None)
    for bad in (-1, 1.5, True, "60"):
        with pytest.raises(ValueError, match="older_than_s"):
            credits.sweep(None, bad)


def test_max_hold_usd_refuses_bad_values_before_db_access():
    principal = guest()
    for bad in (0.05, 1, True, "1.00", D("0"), D("-0.01"), D("NaN"), D("sNaN"),
                D("Infinity"), D("0.0000001"), D("1000000")):
        with pytest.raises(ValueError, match="max_hold_usd"):
            credits.reserve(None, principal, turn_ref="t", max_hold_usd=bad)


class _ContendedConn:
    """Idle fake connection whose first ``failures`` transactions fail to serialize."""

    def __init__(self, failures):
        self.failures = failures
        self.attempts = 0
        self.info = SimpleNamespace(transaction_status=pq.TransactionStatus.IDLE)

    @contextmanager
    def transaction(self):
        yield

    def execute(self, query, params=None):
        # Every attempt starts with SET TRANSACTION ISOLATION LEVEL.
        self.attempts += 1
        if self.attempts <= self.failures:
            raise SerializationFailure("could not serialize access")
        return self

    def cursor(self, row_factory=None):
        return _EmptyCursor()


class _EmptyCursor:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        return self

    def fetchall(self):
        return []


def test_default_retry_budget_survives_fifteen_serialization_failures(monkeypatch):
    sleeps = []
    monkeypatch.setattr(credits.time, "sleep", sleeps.append)
    assert credits.DEFAULT_MAX_ATTEMPTS == 16
    conn = _ContendedConn(failures=15)
    assert credits.sweep(conn, 60) == []
    assert conn.attempts == 16 and len(sleeps) == 15


def test_exhausted_retry_budget_propagates_serialization_failure(monkeypatch):
    sleeps = []
    monkeypatch.setattr(credits.time, "sleep", sleeps.append)
    conn = _ContendedConn(failures=16)
    with pytest.raises(SerializationFailure):
        credits.sweep(conn, 60)
    assert conn.attempts == 16 and len(sleeps) == 15


# --------------------------------------------------------------------------- #
# PostgreSQL
# --------------------------------------------------------------------------- #
def test_reserve_settle_happy_path(ledger):
    conn, principal = ledger.conn, guest()
    account = credits.ensure_account(conn, principal, granted_usd=TRIAL)
    assert (account.granted_usd, account.settled_usd) == (TRIAL, D("0"))
    caps = [(ledger.cap("trial_day"), D("20")), (ledger.cap("trial_ip"), D("0.50"))]

    hold = credits.reserve(conn, principal, turn_ref=ledger.ref("1"), daily_caps=caps)
    assert isinstance(hold, credits.Hold)
    assert hold.amount_usd == TRIAL and isinstance(hold.amount_usd, Decimal)
    assert hold.payer == "leaf_trial"
    assert ledger.counters() == {"trial_day": 250000, "trial_ip": 250000}

    done = credits.settle(conn, hold.hold_id, usage_usd=D("0.10"))
    assert done == credits.Settlement(hold.hold_id, ledger.ref("1"), TRIAL, D("0.10"),
                                      D("0.15"), "turn_usage", "leaf_trial", False)
    assert one(conn, "SELECT settled_usd FROM studio_credit_accounts "
                     "WHERE principal_id = %s", (principal.id,))["settled_usd"] == D("0.10")
    event = one(conn, "SELECT principal_kind, principal_id, usd, source, payer "
                      "FROM studio_usage_events WHERE turn_ref = %s", (ledger.ref("1"),))
    assert event == {"principal_kind": "guest", "principal_id": principal.id,
                     "usd": D("0.10"), "source": "turn_usage", "payer": "leaf_trial"}
    row = one(conn, "SELECT settled_at, settled_usd FROM studio_credit_holds WHERE hold_id = %s",
              (hold.hold_id,))
    assert row["settled_at"] is not None and row["settled_usd"] == D("0.10")
    assert ledger.counters() == {"trial_day": 100000, "trial_ip": 100000}

    nxt = credits.reserve(conn, principal, turn_ref=ledger.ref("2"), daily_caps=caps)
    assert isinstance(nxt, credits.Hold) and nxt.amount_usd == D("0.15")
    # Measured usage rounds up to the micro-dollar, never down.
    done = credits.settle(conn, nxt.hold_id, usage_usd=D("0.0100001"))
    assert done.charged_usd == D("0.010001")


def test_insufficient_credit_and_refusals_charge_nothing(ledger):
    conn = ledger.conn
    assert credits.reserve(conn, guest(), turn_ref=ledger.ref("none")) == credits.Refusal(
        "insufficient_credit", D("0"))
    poor = guest()
    credits.ensure_account(conn, poor, granted_usd=D("0.049999"))
    refusal = credits.reserve(conn, poor, turn_ref=ledger.ref("poor"),
                              daily_caps=[(ledger.cap("trial_day"), D("20"))])
    assert refusal == credits.Refusal("insufficient_credit", D("0.049999"))

    spent = guest()
    credits.ensure_account(conn, spent, granted_usd=TRIAL)
    hold = credits.reserve(conn, spent, turn_ref=ledger.ref("spent-1"))
    credits.settle(conn, hold.hold_id, usage_usd=D("0.21"))
    assert credits.reserve(conn, spent, turn_ref=ledger.ref("spent-2")).reason == (
        "insufficient_credit")
    # Overshoot past the grant is recorded honestly and blocks further turns.
    over = guest()
    credits.ensure_account(conn, over, granted_usd=TRIAL)
    hold = credits.reserve(conn, over, turn_ref=ledger.ref("over-1"))
    assert credits.settle(conn, hold.hold_id, usage_usd=D("0.30")).charged_usd == D("0.30")
    assert credits.reserve(conn, over, turn_ref=ledger.ref("over-2")) == credits.Refusal(
        "insufficient_credit", D("0"))

    # A later cap refusing rolls back the caps charged before it.
    capped = guest()
    credits.ensure_account(conn, capped, granted_usd=TRIAL)
    refusal = credits.reserve(conn, capped, turn_ref=ledger.ref("capped"),
                              daily_caps=[(ledger.cap("a_global"), D("20")),
                                          (ledger.cap("b_ip"), D("0.10"))])
    assert refusal == credits.Refusal("daily_cap", TRIAL, ledger.cap("b_ip"))
    assert ledger.counters() == {}
    assert one(conn, "SELECT count(*) AS n FROM studio_credit_holds WHERE turn_ref = ANY(%s)",
               ([ledger.ref("poor"), ledger.ref("capped")],))["n"] == 0
    assert credits.ensure_account(conn, capped, granted_usd=D("9")).granted_usd == TRIAL


def test_one_open_hold_per_principal(ledger):
    from psycopg.errors import UniqueViolation

    conn = ledger.conn
    principal = credits.Principal("org", f"o-{uuid.uuid4().hex}")
    credits.ensure_account(conn, principal, granted_usd=D("50"))
    hold = credits.reserve(conn, principal, turn_ref=ledger.ref("1"))
    assert hold.amount_usd == D("50") and hold.payer == "leaf_usage"
    assert credits.reserve(conn, principal, turn_ref=ledger.ref("2")) == credits.Refusal(
        "turn_in_progress", D("0"))
    # Replaying the open turn returns the same hold and charges nothing new.
    assert credits.reserve(conn, principal, turn_ref=ledger.ref("1")) == hold
    other = guest()
    credits.ensure_account(conn, other, granted_usd=TRIAL)
    assert credits.reserve(conn, other, turn_ref=ledger.ref("1")).reason == "turn_ref_used"
    # The database enforces the invariant even if reserve() were bypassed.
    with pytest.raises(UniqueViolation):
        conn.execute(
            "INSERT INTO studio_credit_holds (hold_id, principal_kind, principal_id, turn_ref, "
            "amount_usd, payer) VALUES (%s, 'org', %s, %s, 1, 'leaf_usage')",
            (uuid.uuid4(), principal.id, ledger.ref("raw")))
    conn.rollback()

    credits.settle(conn, hold.hold_id, usage_usd=D("1.5"))
    assert credits.reserve(conn, principal, turn_ref=ledger.ref("1")).reason == "turn_ref_used"
    assert credits.set_granted(conn, principal, granted_usd=D("200")).granted_usd == D("200")
    assert credits.reserve(conn, principal, turn_ref=ledger.ref("3")).amount_usd == D("198.5")
    with pytest.raises(credits.AccountNotFound):
        credits.set_granted(conn, credits.Principal("org", f"missing-{ledger.tag}"),
                            granted_usd=D("1"))
    conn.execute("SELECT 1")
    with pytest.raises(RuntimeError, match="idle connection"):
        credits.reserve(conn, principal, turn_ref=ledger.ref("4"))
    conn.rollback()


def test_grant_is_a_cumulative_ceiling(ledger):
    conn = ledger.conn
    principal = credits.Principal("org", f"o-{uuid.uuid4().hex}")
    credits.ensure_account(conn, principal, granted_usd=D("15"))
    hold = credits.reserve(conn, principal, turn_ref=ledger.ref("1"))
    credits.settle(conn, hold.hold_id, usage_usd=D("5"))
    account = credits.ensure_account(conn, principal, granted_usd=D("15"))
    assert account.granted_usd - account.settled_usd == D("10")
    # Setting the grant to the headroom would double-count the spend: refused.
    with pytest.raises(ValueError, match="cumulative ceiling"):
        credits.set_granted(conn, principal, granted_usd=D("4"))
    assert credits.ensure_account(conn, principal, granted_usd=D("1")).granted_usd == D("15")
    nxt = credits.reserve(conn, principal, turn_ref=ledger.ref("2"))
    assert nxt.amount_usd == D("10")
    # Open holds count too: settled 5 + held 10 = 15.
    with pytest.raises(ValueError, match="cumulative ceiling"):
        credits.set_granted(conn, principal, granted_usd=D("14.999999"))
    assert credits.set_granted(conn, principal, granted_usd=D("15")).granted_usd == D("15")


def _race(ledger, jobs):
    """Run each job on its own connection, all released at once."""
    connections = [ledger.connect() for _ in jobs]
    barrier = threading.Barrier(len(jobs))

    def run(pair):
        job, connection = pair
        barrier.wait(timeout=30)
        return job(connection)

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        return list(pool.map(run, zip(jobs, connections)))


def test_concurrent_reserves_for_one_principal_never_exceed_the_credit(ledger):
    conn, principal = ledger.conn, guest()
    credits.ensure_account(conn, principal, granted_usd=TRIAL)
    caps = [(ledger.cap("trial_day"), D("20"))]
    jobs = [lambda c, i=i: credits.reserve(c, principal, turn_ref=ledger.ref(f"same-{i}"),
                                           daily_caps=caps, max_attempts=60)
            for i in range(20)]
    results = _race(ledger, jobs)
    holds = [r for r in results if isinstance(r, credits.Hold)]
    assert len(holds) == 1 and holds[0].amount_usd == TRIAL
    assert {r.reason for r in results if isinstance(r, credits.Refusal)} <= {
        "turn_in_progress", "insufficient_credit"}
    assert one(conn, "SELECT count(*) AS n, sum(amount_usd) AS held FROM studio_credit_holds "
                     "WHERE principal_id = %s", (principal.id,)) == {"n": 1, "held": TRIAL}
    assert ledger.counters() == {"trial_day": 250000}


def test_concurrent_reserves_never_exceed_the_daily_cap(ledger):
    conn = ledger.conn
    principals = [guest() for _ in range(20)]
    for principal in principals:
        credits.ensure_account(conn, principal, granted_usd=TRIAL)
    jobs = [lambda c, p=p, i=i: credits.reserve(
                c, p, turn_ref=ledger.ref(f"cap-{i}"), max_attempts=60,
                daily_caps=[(ledger.cap("trial_day"), D("1.00")),
                            (ledger.cap(f"trial_ip:{i}"), D("0.50"))])
            for i, p in enumerate(principals)]
    results = _race(ledger, jobs)
    holds = [r for r in results if isinstance(r, credits.Hold)]
    assert len(holds) == 4
    assert sum(h.amount_usd for h in holds) == D("1.00")
    assert {r.reason for r in results if isinstance(r, credits.Refusal)} == {"daily_cap"}
    values = ledger.counters()
    assert values.pop("trial_day") == 1000000
    assert sorted(values.values()) == [250000] * 4
    assert one(conn, "SELECT count(*) AS n FROM studio_credit_holds WHERE principal_id = ANY(%s)",
               ([p.id for p in principals],))["n"] == 4


def test_settle_is_idempotent(ledger):
    conn, principal = ledger.conn, guest()
    credits.ensure_account(conn, principal, granted_usd=TRIAL)
    hold = credits.reserve(conn, principal, turn_ref=ledger.ref("idem"),
                           daily_caps=[(ledger.cap("trial_day"), D("20"))])
    first = credits.settle(conn, hold.hold_id, usage_usd=D("0.07"))
    for usage in (D("0.07"), D("0.20"), None):
        again = credits.settle(conn, str(hold.hold_id), usage_usd=usage)
        assert again == credits.Settlement(**{**first.__dict__, "replayed": True})
    assert one(conn, "SELECT settled_usd FROM studio_credit_accounts "
                     "WHERE principal_id = %s", (principal.id,))["settled_usd"] == D("0.07")
    assert one(conn, "SELECT count(*) AS n FROM studio_usage_events WHERE principal_id = %s",
               (principal.id,))["n"] == 1
    assert ledger.counters() == {"trial_day": 70000}
    with pytest.raises(credits.HoldNotFound):
        credits.settle(conn, uuid.uuid4(), usage_usd=D("0.01"))


def test_missing_usage_charges_the_full_hold(ledger):
    conn, principal = ledger.conn, guest()
    credits.ensure_account(conn, principal, granted_usd=TRIAL)
    hold = credits.reserve(conn, principal, turn_ref=ledger.ref("missing-1"),
                           daily_caps=[(ledger.cap("trial_ip"), D("0.50"))])
    done = credits.settle(conn, hold.hold_id, usage_usd=None)
    assert (done.charged_usd, done.released_usd, done.source) == (TRIAL, D("0"), "full_hold")
    assert one(conn, "SELECT usd, source FROM studio_usage_events WHERE turn_ref = %s",
               (ledger.ref("missing-1"),)) == {"usd": TRIAL, "source": "full_hold"}
    assert ledger.counters() == {"trial_ip": 250000}
    assert credits.reserve(conn, principal, turn_ref=ledger.ref("missing-2")).reason == (
        "insufficient_credit")


def test_sweep_settles_stale_holds_at_the_full_hold(ledger):
    conn, stale, fresh = ledger.conn, guest(), guest()
    for principal in (stale, fresh):
        credits.ensure_account(conn, principal, granted_usd=TRIAL)
    old = credits.reserve(conn, stale, turn_ref=ledger.ref("old"))
    new = credits.reserve(conn, fresh, turn_ref=ledger.ref("new"))
    # Other tests' holds may be open in a shared database; look only at ours.
    ours = {old.hold_id, new.hold_id}
    assert [s for s in credits.sweep(conn, 3600, limit=1000) if s.hold_id in ours] == []
    conn.execute("UPDATE studio_credit_holds SET created_at = now() - interval '400 days' "
                 "WHERE hold_id = %s", (old.hold_id,))
    conn.commit()
    swept = [s for s in credits.sweep(conn, 3600, limit=1000) if s.hold_id in ours]
    assert [(s.hold_id, s.charged_usd, s.source, s.replayed) for s in swept] == [
        (old.hold_id, TRIAL, "full_hold", False)]
    assert [s for s in credits.sweep(conn, 3600, limit=1000) if s.hold_id in ours] == []
    # A real settle arriving after the sweep gets the swept result back.
    late = credits.settle(conn, old.hold_id, usage_usd=D("0.01"))
    assert (late.charged_usd, late.source, late.replayed) == (TRIAL, "full_hold", True)
    assert one(conn, "SELECT settled_at FROM studio_credit_holds WHERE hold_id = %s",
               (new.hold_id,))["settled_at"] is None


def test_settle_releases_the_unused_daily_cap(ledger):
    conn = ledger.conn
    caps = [(ledger.cap("trial_day"), D("20")), (ledger.cap("trial_ip"), D("0.40"))]
    first, second = guest(), guest()
    for principal in (first, second):
        credits.ensure_account(conn, principal, granted_usd=TRIAL)
    hold = credits.reserve(conn, first, turn_ref=ledger.ref("1"), daily_caps=caps)
    # The IP cap is full until settle releases the unused part.
    assert credits.reserve(conn, second, turn_ref=ledger.ref("2"), daily_caps=caps) == (
        credits.Refusal("daily_cap", TRIAL, ledger.cap("trial_ip")))
    done = credits.settle(conn, hold.hold_id, usage_usd=D("0.000001"))
    assert done.released_usd == D("0.249999")
    assert ledger.counters() == {"trial_day": 1, "trial_ip": 1}
    hold2 = credits.reserve(conn, second, turn_ref=ledger.ref("2"), daily_caps=caps)
    assert isinstance(hold2, credits.Hold)
    # Usage above the hold is charged in full; the counters record the overshoot.
    done = credits.settle(conn, hold2.hold_id, usage_usd=D("0.26"))
    assert (done.charged_usd, done.released_usd) == (D("0.26"), D("0"))
    assert ledger.counters() == {"trial_day": 260001, "trial_ip": 260001}


def _settled(conn, principal):
    return one(conn, "SELECT settled_usd FROM studio_credit_accounts "
                     "WHERE principal_kind = %s AND principal_id = %s",
               (principal.kind, principal.id))["settled_usd"]


@pytest.mark.parametrize("stale", [False, True])
def test_unverified_paid_turn_releases_credit_and_preserves_review_evidence(ledger, stale):
    conn = ledger.conn
    principal = credits.Principal("org", f"o-{uuid.uuid4().hex}")
    credits.ensure_account(conn, principal, granted_usd=D("50"))
    hold = credits.reserve(conn, principal, turn_ref=ledger.ref("missing"),
                           max_hold_usd=D("1"), daily_caps=[(ledger.cap("org_day"), D("5"))])
    if stale:
        conn.execute("UPDATE studio_credit_holds SET created_at = now() - interval '400 days' "
                     "WHERE hold_id = %s", (hold.hold_id,))
        conn.commit()
        [done] = [s for s in credits.sweep(conn, 3600, limit=1000) if s.hold_id == hold.hold_id]
    else:
        done = credits.settle(conn, hold.hold_id, usage_usd=None)
    assert done == credits.Settlement(hold.hold_id, hold.turn_ref, D("1"), D("0"), D("1"),
                                      "full_hold", "leaf_usage", False)
    assert ledger.counters() == {"org_day": 0}
    assert _settled(conn, principal) == D("0")
    assert one(conn, "SELECT h.amount_usd, e.source, e.usd FROM studio_credit_holds h "
               "JOIN studio_usage_events e USING (turn_ref) WHERE hold_id = %s",
               (hold.hold_id,)) == {"amount_usd": D("1"), "source": "full_hold", "usd": D("0")}
    late = credits.settle(conn, hold.hold_id, usage_usd=D("0.5"))
    assert late.replayed and late.charged_usd == D("0")
    assert credits.reserve(conn, principal, turn_ref=ledger.ref("next")).amount_usd == D("50")


def test_max_hold_caps_an_org_turn_hold(ledger):
    conn = ledger.conn
    caps = [(ledger.cap("org_day"), D("20"))]
    org = credits.Principal("org", f"o-{uuid.uuid4().hex}")
    credits.ensure_account(conn, org, granted_usd=D("50.00"))
    hold = credits.reserve(conn, org, turn_ref=ledger.ref("1"), daily_caps=caps,
                           max_hold_usd=D("1.00"))
    assert isinstance(hold, credits.Hold) and hold.amount_usd == D("1.00")
    assert hold.payer == "leaf_usage"
    assert ledger.counters() == {"org_day": 1000000}
    # A measured turn can consume the reserved amount.
    done = credits.settle(conn, hold.hold_id, usage_usd=D("1"))
    assert (done.charged_usd, done.released_usd, done.source) == (
        D("1.00"), D("0"), "turn_usage")
    assert D("50.00") - _settled(conn, org) == D("49.00")
    assert ledger.counters() == {"org_day": 1000000}

    # A cap below min_usd refuses without a hold or a cap charge.
    assert credits.reserve(conn, org, turn_ref=ledger.ref("2"), daily_caps=caps,
                           min_usd=D("0.05"), max_hold_usd=D("0.04")) == credits.Refusal(
        "insufficient_credit", D("49.00"))
    assert ledger.counters() == {"org_day": 1000000}
    assert one(conn, "SELECT count(*) AS n FROM studio_credit_holds WHERE turn_ref = %s",
               (ledger.ref("2"),))["n"] == 0

    # Remaining below the cap holds only the remaining credit.
    small = credits.Principal("org", f"o-{uuid.uuid4().hex}")
    credits.ensure_account(conn, small, granted_usd=D("0.40"))
    hold = credits.reserve(conn, small, turn_ref=ledger.ref("3"), max_hold_usd=D("1.00"))
    assert isinstance(hold, credits.Hold) and hold.amount_usd == D("0.40")


def test_pre_dispatch_zero_settle_releases_everything(ledger):
    conn, principal = ledger.conn, guest()
    credits.ensure_account(conn, principal, granted_usd=TRIAL)
    caps = [(ledger.cap("trial_day"), D("20")), (ledger.cap("trial_ip"), D("0.50"))]
    hold = credits.reserve(conn, principal, turn_ref=ledger.ref("1"), daily_caps=caps)
    assert hold.amount_usd == TRIAL
    done = credits.settle(conn, hold.hold_id, usage_usd=D("0"))
    assert done == credits.Settlement(hold.hold_id, ledger.ref("1"), TRIAL, D("0"), TRIAL,
                                      "turn_usage", "leaf_trial", False)
    assert _settled(conn, principal) == D("0")
    assert ledger.counters() == {"trial_day": 0, "trial_ip": 0}
    assert one(conn, "SELECT usd, source FROM studio_usage_events WHERE turn_ref = %s",
               (ledger.ref("1"),)) == {"usd": D("0"), "source": "turn_usage"}
    # The turn_ref stays consumed; a fresh turn gets the whole trial back.
    assert credits.reserve(conn, principal, turn_ref=ledger.ref("1"),
                           daily_caps=caps).reason == "turn_ref_used"
    nxt = credits.reserve(conn, principal, turn_ref=ledger.ref("2"), daily_caps=caps)
    assert isinstance(nxt, credits.Hold) and nxt.amount_usd == TRIAL
    assert ledger.counters() == {"trial_day": 250000, "trial_ip": 250000}


def test_overshoot_settle_charges_full_usage_to_account_and_caps(ledger):
    conn, principal = ledger.conn, guest()
    credits.ensure_account(conn, principal, granted_usd=TRIAL)
    caps = [(ledger.cap("trial_day"), D("20")), (ledger.cap("trial_ip"), D("0.50"))]
    hold = credits.reserve(conn, principal, turn_ref=ledger.ref("1"), daily_caps=caps)
    done = credits.settle(conn, hold.hold_id, usage_usd=D("0.30"))
    assert (done.charged_usd, done.released_usd, done.source) == (
        D("0.30"), D("0"), "turn_usage")
    assert _settled(conn, principal) == D("0.30")
    assert one(conn, "SELECT usd FROM studio_usage_events WHERE turn_ref = %s",
               (ledger.ref("1"),))["usd"] == D("0.30")
    assert ledger.counters() == {"trial_day": 300000, "trial_ip": 300000}


# --------------------------------------------------------------------------- #
# Studio Lite free AI grant (0141, studio_free_grants.py). Money invariants.
# --------------------------------------------------------------------------- #
GRANT_KEY = b"free-grant-test-key-" * 2


@pytest.fixture
def grant_key(monkeypatch):
    from leaf_platform import studio_byok

    monkeypatch.setattr(studio_byok, "fingerprint_hmac_key", lambda: GRANT_KEY)


def test_free_grant_settle_amount_is_the_money_rule():
    from leaf_platform import studio_free_grants as grants

    assert str(grants.settle_amount("metered", D("0.031"))) == "0.031000"
    assert grants.settle_amount("metered", 0.031) == D("0.031000")
    # Measured cost rounds UP to the micro-dollar; float noise never adds one.
    assert grants.settle_amount("metered", D("0.0000001")) == D("0.000001")
    assert grants.settle_amount("metered", 1e-07) == D("0.000001")
    assert grants.settle_amount("metered", 0.1) == D("0.100000")
    assert grants.settle_amount("metered", D("0")) == D("0")
    # Overshoot is charged in full; the ledger handles it.
    assert grants.settle_amount("metered", D("2.5")) == D("2.500000")
    for cost in (None, D("1"), 0.2):
        assert grants.settle_amount("no_model", cost) == D("0")
    # None means the full hold, read by the ledger from its own locked hold row.
    for outcome in ("unknown", "timeout", "", None):
        assert grants.settle_amount(outcome, D("0.01")) is None
    for bad in (None, -1, D("-1"), -0.01, D("NaN"), D("sNaN"), float("nan"), float("inf"),
                D("Infinity"), D("-Infinity"), True, "0.03", D("1000000")):
        assert grants.settle_amount("metered", bad) is None, bad

    class OddRepr(float):
        def __repr__(self):
            return "not a number"

    class NoFloat(float):
        def __float__(self):
            raise OverflowError("no float")

    # A float subclass is costed by its float value; a failed conversion never
    # raises and falls back to the full hold.
    assert grants.settle_amount("metered", OddRepr(0.031)) == D("0.031000")
    assert grants.settle_amount("metered", NoFloat(0.031)) is None


def test_free_grant_identity_and_principal_fail_closed(grant_key):
    from leaf_platform import studio_free_grants as grants

    org = uuid.uuid4()
    assert grants.principal(org) == credits.Principal("org", f"trial:{org}")
    assert grants.principal(str(org).upper()) == grants.principal(org)
    for bad in ("not-a-uuid", "", None, 7, "trial:" + str(org)):
        with pytest.raises(ValueError, match="org_id"):
            grants.principal(bad)
    first = grants.identity_hmac("auth0|alice")
    assert len(first) == 64 and set(first) <= set("0123456789abcdef")
    assert grants.identity_hmac("auth0|alice") == first
    assert grants.identity_hmac("auth0|bob") != first
    assert len(grants.identity_hmac("x" * 256)) == 64
    key_id = grants.key_id()
    assert len(key_id) == 16 and set(key_id) <= set("0123456789abcdef")
    assert grants.key_id() == key_id
    for bad in ("", "x" * 257, None, b"auth0|alice", 7):
        with pytest.raises(ValueError, match="subject"):
            grants.identity_hmac(bad)
    # Inputs are refused before any database access (conn=None).
    with pytest.raises(ValueError, match="org_id"):
        grants.ensure_free_grant(None, "not-a-uuid", "auth0|alice")
    with pytest.raises(ValueError, match="subject"):
        grants.ensure_free_grant(None, org, "")
    for bad in (None, 0.5, 1, True, D("0"), D("-0.5"), D("NaN"), D("Infinity")):
        with pytest.raises(ValueError, match="cap_usd"):
            grants.reserve_grant_turn(None, org, turn_ref="t", cap_usd=bad,
                                      daily_cap_usd=D("10"))
        with pytest.raises(ValueError, match="daily_cap_usd"):
            grants.reserve_grant_turn(None, org, turn_ref="t", cap_usd=D("0.50"),
                                      daily_cap_usd=bad)


def test_free_grant_is_one_lifetime_grant_per_identity(ledger, grant_key):
    from leaf_platform import studio_free_grants as grants

    conn, org, second = ledger.conn, uuid.uuid4(), uuid.uuid4()
    subject = f"auth0|{ledger.tag}"
    assert grants.ensure_free_grant(conn, org, subject) == D("1.000000")
    assert grants.ensure_free_grant(conn, org, subject) == D("1.000000")
    assert grants.budget_summary(conn, org) == {
        "granted_usd": D("1"), "remaining_usd": D("1"), "exhausted": False}
    # The same identity in a second org starts exhausted.
    assert grants.ensure_free_grant(conn, second, subject) == D("0")
    assert grants.budget_summary(conn, second) == {
        "granted_usd": D("0"), "remaining_usd": D("0"), "exhausted": True}
    assert grants.reserve_grant_turn(
        conn, second, turn_ref=ledger.ref("second"), cap_usd=D("0.50"),
        daily_cap_usd=D("999999")) == credits.Refusal("insufficient_credit", D("0"))
    claims = conn.execute("SELECT org_id, granted_usd FROM studio_free_grant_claims "
                          "WHERE identity_hmac = %s", (grants.identity_hmac(subject),)).fetchall()
    conn.commit()
    assert claims == [{"org_id": org, "granted_usd": D("1")}]
    # No account reads as exhausted.
    assert grants.budget_summary(conn, uuid.uuid4()) == {
        "granted_usd": D("0"), "remaining_usd": D("0"), "exhausted": True}


def test_free_grant_concurrent_orgs_for_one_identity_grant_once(ledger, grant_key):
    from leaf_platform import studio_free_grants as grants

    subject, orgs = f"auth0|{ledger.tag}-race", [uuid.uuid4() for _ in range(4)]
    connections = [ledger.connect() for _ in orgs]
    with ThreadPoolExecutor(len(orgs)) as pool:
        granted = list(pool.map(lambda pair: grants.ensure_free_grant(pair[0], pair[1], subject),
                                zip(connections, orgs)))
    assert sorted(granted) == [D("0"), D("0"), D("0"), D("1")]


def test_free_grant_turns_settle_by_outcome(ledger, grant_key):
    from leaf_platform import studio_free_grants as grants

    conn, org = ledger.conn, uuid.uuid4()
    grants.ensure_free_grant(conn, org, f"auth0|{ledger.tag}")
    cap, daily = D("0.50"), D("999999")

    def turn(name):
        hold = grants.reserve_grant_turn(conn, org, turn_ref=ledger.ref(name), cap_usd=cap,
                                         daily_cap_usd=daily)
        assert isinstance(hold, credits.Hold), hold
        assert (hold.principal, hold.payer) == (grants.principal(org), "leaf_usage")
        return hold

    def remaining():
        return grants.budget_summary(conn, org)["remaining_usd"]

    hold = turn("1")
    assert hold.amount_usd == D("0.50") and remaining() == D("0.50")
    done = grants.settle_grant_turn(conn, hold.hold_id, outcome="metered", cost_usd=D("0.031"))
    assert (done.charged_usd, done.source) == (D("0.031"), "turn_usage")
    assert remaining() == D("0.969")
    again = grants.settle_grant_turn(conn, hold.hold_id, outcome="unknown", cost_usd=None)
    assert again.replayed and again.charged_usd == D("0.031")

    # A confirmed pre-model failure charges nothing and frees the grant.
    hold = turn("2")
    done = grants.settle_grant_turn(conn, hold.hold_id, outcome="no_model", cost_usd=None)
    assert (done.charged_usd, done.released_usd) == (D("0"), D("0.50"))
    assert remaining() == D("0.969")

    # An unknown outcome (or a metered one with an invalid cost) charges the
    # ledger's own full hold, never zero.
    hold = turn("3")
    done = grants.settle_grant_turn(conn, hold.hold_id, outcome="metered", cost_usd=D("NaN"))
    assert (done.charged_usd, done.released_usd, done.source) == (D("0.50"), D("0"), "full_hold")
    assert remaining() == D("0.469")

    # The hold is min(remaining, cap); metered overshoot is charged in full.
    hold = turn("4")
    assert hold.amount_usd == D("0.469")
    done = grants.settle_grant_turn(conn, hold.hold_id, outcome="metered", cost_usd=0.5)
    assert done.charged_usd == D("0.50")
    assert grants.budget_summary(conn, org) == {
        "granted_usd": D("1"), "remaining_usd": D("0"), "exhausted": True}
    assert _settled(conn, grants.principal(org)) == D("1.031")
    assert grants.reserve_grant_turn(
        conn, org, turn_ref=ledger.ref("5"), cap_usd=cap,
        daily_cap_usd=daily) == credits.Refusal("insufficient_credit", D("0"))


def test_free_grant_daily_cap_refuses_without_a_hold(ledger, grant_key):
    from leaf_platform import studio_free_grants as grants

    conn, org = ledger.conn, uuid.uuid4()
    grants.ensure_free_grant(conn, org, f"auth0|{ledger.tag}")
    refusal = grants.reserve_grant_turn(conn, org, turn_ref=ledger.ref("1"), cap_usd=D("0.50"),
                                        daily_cap_usd=D("0.10"))
    assert refusal == credits.Refusal("daily_cap", D("1"), "free_grant_day")
    assert one(conn, "SELECT count(*) AS n FROM studio_credit_holds WHERE turn_ref = %s",
               (ledger.ref("1"),))["n"] == 0
    assert grants.budget_summary(conn, org)["remaining_usd"] == D("1")


def test_free_grant_unknown_and_stale_turns_charge_the_full_hold(ledger, grant_key, monkeypatch):
    """A swept or unknown grant turn is never free: the full hold is charged and its
    daily cap charge stays. Paid org usage keeps releasing a missing-usage hold."""
    from leaf_platform import studio_free_grants as grants

    monkeypatch.setattr(grants, "DAILY_CAP_KEY", ledger.cap("free_grant_day"))
    conn, org = ledger.conn, uuid.uuid4()
    grants.ensure_free_grant(conn, org, f"auth0|{ledger.tag}")
    cap, daily = D("0.40"), D("999999")
    hold = grants.reserve_grant_turn(conn, org, turn_ref=ledger.ref("unknown"), cap_usd=cap,
                                     daily_cap_usd=daily)
    done = grants.settle_grant_turn(conn, hold.hold_id, outcome="unknown", cost_usd=D("0.01"))
    assert done == credits.Settlement(hold.hold_id, hold.turn_ref, D("0.40"), D("0.40"), D("0"),
                                      "full_hold", "leaf_usage", False)
    assert ledger.counters() == {"free_grant_day": 400000}

    stale = grants.reserve_grant_turn(conn, org, turn_ref=ledger.ref("stale"), cap_usd=cap,
                                      daily_cap_usd=daily)
    assert isinstance(stale, credits.Hold) and stale.amount_usd == D("0.40")
    paid = credits.Principal("org", str(uuid.uuid4()))
    credits.ensure_account(conn, paid, granted_usd=D("50"))
    paid_hold = credits.reserve(conn, paid, turn_ref=ledger.ref("paid"), max_hold_usd=D("1"),
                                daily_caps=[(ledger.cap("org_day"), D("5"))])
    conn.execute("UPDATE studio_credit_holds SET created_at = created_at - interval '1 hour' "
                 "WHERE hold_id = ANY(%s)", ([stale.hold_id, paid_hold.hold_id],))
    conn.commit()
    ours = {stale.hold_id, paid_hold.hold_id}
    swept = {s.hold_id: s for s in credits.sweep(conn, 600, limit=1000) if s.hold_id in ours}
    assert swept[stale.hold_id] == credits.Settlement(
        stale.hold_id, stale.turn_ref, D("0.40"), D("0.40"), D("0"), "full_hold", "leaf_usage",
        False)
    assert grants.budget_summary(conn, org)["remaining_usd"] == D("0.20")
    # Ordinary paid org usage is unchanged: a swept hold charges 0 and frees its cap.
    assert swept[paid_hold.hold_id] == credits.Settlement(
        paid_hold.hold_id, paid_hold.turn_ref, D("1"), D("0"), D("1"), "full_hold", "leaf_usage",
        False)
    assert _settled(conn, paid) == D("0")
    assert ledger.counters() == {"free_grant_day": 800000, "org_day": 0}

    # The real settle arriving after the sweep is a replay that changes nothing.
    late = grants.settle_grant_turn(conn, stale.hold_id, outcome="metered", cost_usd=D("0.01"))
    assert late.replayed and (late.charged_usd, late.source) == (D("0.40"), "full_hold")
    assert grants.budget_summary(conn, org)["remaining_usd"] == D("0.20")
    assert _settled(conn, grants.principal(org)) == D("0.80")
    assert ledger.counters() == {"free_grant_day": 800000, "org_day": 0}


def test_free_grant_two_identities_racing_on_one_org_grant_once(ledger, grant_key):
    from leaf_platform import studio_free_grants as grants

    conn, org = ledger.conn, uuid.uuid4()
    subjects = [f"auth0|{ledger.tag}-a", f"auth0|{ledger.tag}-b"]
    granted = _race(ledger, [lambda c, s=s: grants.ensure_free_grant(c, org, s, max_attempts=60)
                             for s in subjects])
    assert granted == [D("1"), D("1")]
    claims = conn.execute("SELECT identity_hmac FROM studio_free_grant_claims WHERE org_id = %s",
                          (org,)).fetchall()
    conn.commit()
    assert len(claims) == 1
    [winner] = [s for s in subjects if grants.identity_hmac(s) == claims[0]["identity_hmac"]]
    [loser] = [s for s in subjects if s != winner]
    # The losing identity's grant is still unclaimed; the winner's is spent.
    assert grants.ensure_free_grant(conn, uuid.uuid4(), loser) == D("1")
    assert grants.ensure_free_grant(conn, uuid.uuid4(), winner) == D("0")


def test_free_grant_claim_under_another_key_fails_closed(ledger, grant_key):
    """A fingerprint key rotated without migrating claims never reopens grants."""
    from leaf_platform import studio_free_grants as grants

    conn = ledger.conn
    other_key = "0" * 16 if grants.key_id() != "0" * 16 else "f" * 16
    foreign = uuid.uuid4().hex * 2
    conn.execute("INSERT INTO studio_free_grant_claims "
                 "(identity_hmac, org_id, granted_usd, key_id) VALUES (%s, %s, 1, %s)",
                 (foreign, uuid.uuid4(), other_key))
    conn.commit()
    subject, org = f"auth0|{ledger.tag}-rotated", uuid.uuid4()
    try:
        assert grants.ensure_free_grant(conn, org, subject) == D("0")
        assert grants.budget_summary(conn, org)["exhausted"] is True
        assert one(conn, "SELECT count(*) AS n FROM studio_free_grant_claims "
                         "WHERE identity_hmac = %s", (grants.identity_hmac(subject),))["n"] == 0
    finally:
        conn.rollback()
        conn.execute("DELETE FROM studio_free_grant_claims WHERE identity_hmac = %s", (foreign,))
        conn.commit()
    # With the claims consistent again, a new org for the same identity is granted.
    assert grants.ensure_free_grant(conn, uuid.uuid4(), subject) == D("1")


# --------------------------------------------------------------------------- #
# Free AI grant daily-cap waitlist (0142, S4). Money invariants: past the daily
# cap a new account is queued, never granted; the queue is FIFO and admits at
# most floor(headroom / GRANT_USD) per sweep; a started account is never queued.
# --------------------------------------------------------------------------- #
@pytest.fixture
def waitlist(ledger, grant_key, monkeypatch):
    """A per-test free_grant_day counter and an empty queue; queued rows cleaned up."""
    from leaf_platform import studio_free_grants as grants

    monkeypatch.setattr(grants, "DAILY_CAP_KEY", ledger.cap("free_grant_day"))
    conn, orgs = ledger.conn, []
    conn.execute("DELETE FROM studio_free_grant_waitlist WHERE admitted_at IS NULL")
    conn.commit()

    def org():
        orgs.append(uuid.uuid4())
        return orgs[-1]

    try:
        yield SimpleNamespace(grants=grants, conn=conn, org=org)
    finally:
        conn.rollback()
        conn.execute("DELETE FROM studio_free_grant_waitlist WHERE org_id = ANY(%s)", (orgs,))
        conn.commit()


def test_free_grant_waitlist_inputs_fail_closed_before_the_database(grant_key):
    from leaf_platform import studio_free_grants as grants

    org = uuid.uuid4()
    for bad in (None, 25, 0.5, True, D("0"), D("-1"), D("NaN")):
        with pytest.raises(ValueError, match="daily_cap_usd"):
            grants.admit_or_queue(None, org, "auth0|alice", daily_cap_usd=bad)
        with pytest.raises(ValueError, match="daily_cap_usd"):
            grants.admit_waitlisted(None, daily_cap_usd=bad)
    with pytest.raises(ValueError, match="subject"):
        grants.admit_or_queue(None, org, "", daily_cap_usd=D("25"))
    with pytest.raises(ValueError, match="org_id"):
        grants.admit_or_queue(None, "not-a-uuid", "auth0|alice", daily_cap_usd=D("25"))
    for bad in (0, 1001, True, "5"):
        with pytest.raises(ValueError, match="limit"):
            grants.admit_waitlisted(None, daily_cap_usd=D("25"), limit=bad)
        with pytest.raises(ValueError, match="limit"):
            grants.pending_admission_emails(None, bad)


def test_free_grant_waitlist_admits_queues_fifo_and_sweeps(waitlist, ledger):
    from datetime import timedelta, timezone

    g, conn, tag = waitlist.grants, waitlist.conn, ledger.tag
    roomy, tight = D("25"), D("0.5")

    def admit(org, who, cap):
        return g.admit_or_queue(conn, org, f"auth0|{tag}-{who}", daily_cap_usd=cap)

    # A started account (grant account exists) is never queued, even with no headroom.
    started = waitlist.org()
    assert g.ensure_free_grant(conn, started, f"auth0|{tag}-started") == D("1")
    a = admit(started, "started", tight)
    assert (a.state, a.granted_usd, a.position, a.headroom_usd) == ("granted", D("1"), None,
                                                                    D("0.5"))
    # Empty queue and headroom >= one grant: granted.
    fresh = waitlist.org()
    a = admit(fresh, "fresh", roomy)
    assert (a.state, a.granted_usd, a.headroom_usd) == ("granted", D("1"), D("25"))
    assert g.budget_summary(conn, fresh)["granted_usd"] == D("1")

    # Headroom below one grant: queued, with no grant account and no claim.
    first, second, late = waitlist.org(), waitlist.org(), waitlist.org()
    q1 = admit(first, "1", tight)
    assert (q1.state, q1.granted_usd, q1.position) == ("waitlisted", D("0"), 1)
    reset = q1.admits_at.astimezone(timezone.utc)
    assert q1.admits_at == q1.resets_at and (reset.hour, reset.minute, reset.second) == (0, 0, 0)
    assert timedelta(0) < q1.admits_at - q1.queued_at <= timedelta(days=1)
    assert g.budget_summary(conn, first) == {
        "granted_usd": D("0"), "remaining_usd": D("0"), "exhausted": True,
        "waitlist": {"position": 1, "queued_at": q1.queued_at, "admits_at": q1.admits_at}}
    assert one(conn, "SELECT count(*) AS n FROM studio_free_grant_claims WHERE org_id = %s",
               (first,))["n"] == 0
    assert admit(second, "2", tight).position == 2
    again = admit(first, "1", tight)  # idempotent: the original queued_at is kept
    assert (again.state, again.position, again.queued_at) == ("waitlisted", 1, q1.queued_at)
    # Headroom is back, but a new account still queues behind the earlier ones.
    q3 = admit(late, "late", roomy)
    assert (q3.state, q3.position) == ("waitlisted", 3)
    assert g.reserve_grant_turn(conn, late, turn_ref=ledger.ref("late"), cap_usd=D("0.50"),
                                daily_cap_usd=roomy) == credits.Refusal("insufficient_credit",
                                                                        D("0"))

    # The sweep admits FIFO, at most floor(headroom / 1) per call, and is idempotent.
    assert g.admit_waitlisted(conn, daily_cap_usd=tight) == 0
    assert g.admit_waitlisted(conn, daily_cap_usd=D("2.5")) == 2
    for org in (first, second):
        assert g.budget_summary(conn, org)["granted_usd"] == D("1")
        assert admit(org, "x", tight).state == "granted"
    assert g.budget_summary(conn, late)["waitlist"]["position"] == 1
    # The head of the queue admits itself once headroom is back.
    a = admit(late, "late", roomy)
    assert (a.state, a.granted_usd) == ("granted", D("1"))
    assert g.admit_waitlisted(conn, daily_cap_usd=roomy) == 0

    # S5 hooks: admitted, not yet emailed, with the stored subject.
    ours = {first: f"auth0|{tag}-1", second: f"auth0|{tag}-2", late: f"auth0|{tag}-late"}
    for org in ours:
        g.record_waitlist_email(conn, org, "ready@example.org")
    pending = {row["org_id"]: row["subject_ref"]
               for row in g.pending_admission_emails(conn, 1000) if row["org_id"] in ours}
    assert pending == ours
    # Seed a claimed row without unpausing delivery in the shared database.
    with conn.transaction():
        attempt = conn.execute(
            "UPDATE studio_free_grant_waitlist SET email_status = 'sending', email_attempted_at = now() "
            "WHERE org_id = %s RETURNING email_generation, email_attempted_at", (first,),
        ).fetchone()
    claim = dict(generation=attempt["email_generation"], attempted_at=attempt["email_attempted_at"])
    assert g.mark_emailed(conn, first, **claim) is True
    assert g.mark_emailed(conn, first, **claim) is False
    assert first not in {row["org_id"] for row in g.pending_admission_emails(conn, 1000)}

    # Headroom is the daily counter, settled plus held: a 0.5 hold leaves 0.4 of 0.9.
    hold = g.reserve_grant_turn(conn, started, turn_ref=ledger.ref("hold"), cap_usd=D("0.50"),
                                daily_cap_usd=roomy)
    assert isinstance(hold, credits.Hold)
    a = admit(waitlist.org(), "held", D("0.9"))
    assert (a.state, a.headroom_usd, a.position) == ("waitlisted", D("0.4"), 1)


def test_free_grant_daily_cap_notice_fires_once_per_day(waitlist, ledger):
    g, conn, tag = waitlist.grants, waitlist.conn, ledger.tag
    day = one(conn, "SELECT to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS day")["day"]
    conn.execute("DELETE FROM studio_free_grant_cap_days WHERE day = %s", (day,))
    conn.commit()
    first = g.admit_or_queue(conn, waitlist.org(), f"auth0|{tag}-n1", daily_cap_usd=D("0.5"))
    assert first.notice == {"day": day, "spent_usd": D("0"), "waitlist_count": 1}
    second = g.admit_or_queue(conn, waitlist.org(), f"auth0|{tag}-n2", daily_cap_usd=D("0.5"))
    assert (second.state, second.notice) == ("waitlisted", None)
    assert g.note_daily_cap_reached(conn) is None
    # A started account refused for the daily cap is the day's first event too.
    conn.execute("DELETE FROM studio_free_grant_cap_days WHERE day = %s", (day,))
    conn.commit()
    assert g.note_daily_cap_reached(conn) == {"day": day, "spent_usd": D("0"),
                                              "waitlist_count": 2}
    assert g.note_daily_cap_reached(conn) is None


def test_free_grant_queueing_behind_others_with_headroom_records_no_cap_day(waitlist, ledger):
    """Queueing only because an earlier org is ahead (headroom still >= one
    grant) is not a cap hit: no cap-day row and no alarm, so the day's real
    cap alarm is not suppressed. A queueing for headroom < 1 records one."""
    g, conn, tag = waitlist.grants, waitlist.conn, ledger.tag
    day = one(conn, "SELECT to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS day")["day"]

    def cap_days():
        return one(conn, "SELECT count(*) AS n FROM studio_free_grant_cap_days WHERE day = %s",
                   (day,))["n"]

    earlier = g.admit_or_queue(conn, waitlist.org(), f"auth0|{tag}-e", daily_cap_usd=D("0.5"))
    assert earlier.state == "waitlisted"
    conn.execute("DELETE FROM studio_free_grant_cap_days WHERE day = %s", (day,))
    conn.commit()
    behind = g.admit_or_queue(conn, waitlist.org(), f"auth0|{tag}-b", daily_cap_usd=D("25"))
    assert (behind.state, behind.position, behind.headroom_usd) == ("waitlisted", 2, D("25"))
    assert behind.notice is None and cap_days() == 0
    capped = g.admit_or_queue(conn, waitlist.org(), f"auth0|{tag}-c", daily_cap_usd=D("0.5"))
    assert capped.notice == {"day": day, "spent_usd": D("0"), "waitlist_count": 3}
    assert cap_days() == 1


def test_admission_email_pause_claim_and_daily_retry_limit(waitlist, ledger):
    g, conn, org = waitlist.grants, waitlist.conn, waitlist.org()
    subject = f"auth0|{ledger.tag}-mail"
    g.admit_or_queue(conn, org, subject, daily_cap_usd=D("0.5"))
    g.admit_waitlisted(conn, daily_cap_usd=D("2"))
    assert g.email_settings(conn)["admission_emails_paused"] is True
    assert g.claim_admission_email(conn, org) is None
    # Never commit an unpause in the shared test database.
    with conn.transaction(force_rollback=True):
        g.set_admission_emails_paused(conn, False)
        assert g.claim_admission_email(conn, org) is None
        g.record_waitlist_email(conn, org, "verified@example.org")
        g.set_admission_emails_paused(conn, True)
        assert g.claim_admission_email(conn, org) is None
        g.set_admission_emails_paused(conn, False)
        for _ in range(3):
            attempt = g.claim_admission_email(conn, org)
            assert attempt["email"] == "verified@example.org"
            assert attempt["email_generation"] == 0
            assert g.claim_admission_email(conn, org) is None
            g.record_admission_email_failure(
                conn, org, generation=attempt["email_generation"],
                attempted_at=attempt["email_attempted_at"], http_status=429,
            )
        assert g.claim_admission_email(conn, org) is None
        row = conn.execute("SELECT email_attempts, email_status, email_http_status "
                           "FROM studio_free_grant_waitlist WHERE org_id = %s", (org,)).fetchone()
        assert row == {"email_attempts": 3, "email_status": "failed", "email_http_status": 429}
        snapshot = "SELECT * FROM studio_free_grant_waitlist WHERE org_id = %s"
        before = conn.execute(snapshot, (org,)).fetchone()
        reset = g.resend_admission_email(conn, org)
        assert reset == g.admin_summary(conn, D("2"))["resets_at"]
        assert conn.execute(snapshot, (org,)).fetchone() == before
        conn.execute("UPDATE studio_free_grant_waitlist SET email_attempted_at = now() - "
                     "interval '24 hours' WHERE org_id = %s", (org,))
        # The refused resend left today's marker unused. Only the sender resets attempts.
        assert g.resend_admission_email(conn, org) is True
        assert conn.execute(snapshot, (org,)).fetchone()["email_attempts"] == 3
        attempt = g.claim_admission_email(conn, org)
        g.record_admission_email_failure(conn, org, generation=attempt["email_generation"],
                                         attempted_at=attempt["email_attempted_at"])
        row = conn.execute("SELECT email_attempts, email_status FROM studio_free_grant_waitlist "
                           "WHERE org_id = %s", (org,)).fetchone()
        assert row == {"email_attempts": 1, "email_status": "failed"}


def test_resend_keeps_failed_attempt_in_daily_count(waitlist, ledger):
    g, conn, org = waitlist.grants, waitlist.conn, waitlist.org()
    g.admit_or_queue(conn, org, f"auth0|{ledger.tag}-retry", daily_cap_usd=D("0.5"))
    g.admit_waitlisted(conn, daily_cap_usd=D("2"))
    g.record_waitlist_email(conn, org, "retry@example.org")
    with conn.transaction(force_rollback=True):
        g.set_admission_emails_paused(conn, False)
        first = g.claim_admission_email(conn, org)
        g.record_admission_email_failure(conn, org, generation=first["email_generation"],
                                         attempted_at=first["email_attempted_at"], http_status=429)
        assert g.resend_admission_email(conn, org) is True
        row = conn.execute("SELECT email_attempts, email_attempted_at, email_generation, "
                           "email_status, email_http_status FROM studio_free_grant_waitlist "
                           "WHERE org_id = %s", (org,)).fetchone()
        assert row == {"email_attempts": 1, "email_attempted_at": first["email_attempted_at"],
                       "email_generation": 1, "email_status": None, "email_http_status": None}
        assert g.claim_admission_email(conn, org)["email_generation"] == 1


def test_waitlist_email_becomes_due_on_late_verified_capture(waitlist, ledger):
    g, conn, org = waitlist.grants, waitlist.conn, waitlist.org()
    subject = f"auth0|{ledger.tag}-missing"
    g.admit_or_queue(conn, org, subject, daily_cap_usd=D("0.5"))
    g.admit_waitlisted(conn, daily_cap_usd=D("2"))
    row = next(r for r in g.admin_waitlist(conn, 200)["rows"] if r["org_id"] == org)
    assert row["email_status"] == "no_address"
    conn.execute("UPDATE studio_free_grant_waitlist SET admitted_at = now() - "
                 "interval '8 days' WHERE org_id = %s", (org,))
    conn.commit()
    assert org not in {r["org_id"] for r in g.pending_admission_emails(conn, 1000)}
    with conn.transaction(force_rollback=True):
        g.set_admission_emails_paused(conn, False)
        assert g.claim_admission_email(conn, org) is None
        conn.execute("UPDATE studio_free_grant_waitlist SET email = 'unverified@example.org' "
                     "WHERE org_id = %s", (org,))
        assert g.claim_admission_email(conn, org) is None
        assert conn.execute("SELECT email_attempts FROM studio_free_grant_waitlist "
                            "WHERE org_id = %s", (org,)).fetchone()["email_attempts"] == 0

    # Older senders persisted this status. A capture alone must make the row due.
    conn.execute("UPDATE studio_free_grant_waitlist SET email_status = 'no_address' "
                 "WHERE org_id = %s", (org,))
    conn.commit()
    assert g.needs_waitlist_email(conn, org, subject)
    g.record_waitlist_email(conn, org, "late@example.org", subject=subject)
    assert org in {r["org_id"] for r in g.pending_admission_emails(conn, 1000)}
    with conn.transaction(force_rollback=True):
        g.set_admission_emails_paused(conn, False)
        # The verified address can change between the pending scan and the claim.
        assert g.needs_waitlist_email(conn, org, subject)
        g.record_waitlist_email(conn, org, "latest@example.org", subject=subject)
        attempt = g.claim_admission_email(conn, org)
        assert (attempt["email"], attempt["email_generation"]) == ("latest@example.org", 0)


def test_expired_sending_retries_same_generation_and_rejects_stale_results(waitlist, ledger):
    g, conn, org = waitlist.grants, waitlist.conn, waitlist.org()
    g.admit_or_queue(conn, org, f"auth0|{ledger.tag}-crash", daily_cap_usd=D("0.5"))
    g.admit_waitlisted(conn, daily_cap_usd=D("2"))
    g.record_waitlist_email(conn, org, "retry@example.org")
    stale = one(conn, "UPDATE studio_free_grant_waitlist SET email_status = 'sending', "
                "email_attempts = 1, email_attempted_at = now() - interval '6 minutes' "
                "WHERE org_id = %s RETURNING email_attempted_at", (org,))
    assert org in {r["org_id"] for r in g.pending_admission_emails(conn, 1000)}
    with conn.transaction(force_rollback=True):
        g.set_admission_emails_paused(conn, False)
        retry = g.claim_admission_email(conn, org)
        assert retry["email_generation"] == 0
        g.record_admission_email_failure(conn, org, generation=0, attempted_at=stale["email_attempted_at"])
        assert not g.mark_emailed(conn, org, generation=0, attempted_at=stale["email_attempted_at"])
        assert g.mark_emailed(conn, org, generation=0, attempted_at=retry["email_attempted_at"])
        assert g.claim_admission_email(conn, org) is None


@pytest.mark.parametrize(("address", "masked"), [
    ("alice@example.org", "a***@example.org"), ("x@example.org", "x***@example.org"),
    (None, None), ("", None), ("bad@alice@example.org", None),
])
def test_trial_admin_email_mask(address, masked):
    from leaf_platform import studio_free_grants as grants

    assert grants._masked_email(address) == masked


def test_trial_admin_waitlist_redacts_identity_and_pages_by_position(waitlist, ledger):
    g, conn = waitlist.grants, waitlist.conn
    first, second = waitlist.org(), waitlist.org()
    subject = f"auth0|{ledger.tag}-private"
    g.admit_or_queue(conn, first, subject, daily_cap_usd=D("0.5"))
    g.admit_or_queue(conn, second, subject + "-2", daily_cap_usd=D("0.5"))
    with conn.transaction(force_rollback=True):
        assert g.needs_waitlist_email(conn, first, subject)
        assert not g.needs_waitlist_email(conn, first, subject + "-2")
        g.record_waitlist_email(conn, first, "private@example.org", subject=subject)
        g.record_waitlist_email(conn, first, "other@example.org", subject=subject + "-2")
        g.set_admission_emails_paused(conn, False)
        assert g.claim_admission_email(conn, first) is None
        stored = conn.execute("SELECT email, email_verified_at FROM studio_free_grant_waitlist "
                              "WHERE org_id = %s", (first,)).fetchone()
        assert stored["email"] == "private@example.org" and stored["email_verified_at"] is not None
        page = g.admin_waitlist(conn, limit=1)
        row, = page["rows"]
        assert set(row) == {"org_id", "position", "email_masked", "queued_at", "admitted_at",
                            "emailed_at", "email_status"}
        assert (row["org_id"], row["position"], row["email_masked"]) == (
            first, 1, "p***@example.org")
        assert subject not in repr(page) and "private@example.org" not in repr(page)
        row, = g.admin_waitlist(conn, limit=1, cursor=page["next_cursor"])["rows"]
        assert (row["org_id"], row["position"], row["email_masked"]) == (second, 2, None)


def test_trial_admin_resend_once_per_utc_day_even_after_delivery(waitlist, ledger):
    g, conn, org = waitlist.grants, waitlist.conn, waitlist.org()
    assert g.resend_admission_email(conn, org) is None
    g.admit_or_queue(conn, org, f"auth0|{ledger.tag}-resend", daily_cap_usd=D("0.5"))
    assert g.resend_admission_email(conn, org) is None
    assert g.admit_waitlisted(conn, daily_cap_usd=D("2")) == 1
    g.record_waitlist_email(conn, org, "resend@example.org")
    with conn.transaction(force_rollback=True):
        g.set_admission_emails_paused(conn, False)
        attempt = g.claim_admission_email(conn, org)
        assert g.mark_emailed(conn, org, generation=attempt["email_generation"],
                              attempted_at=attempt["email_attempted_at"])
        g.record_waitlist_email(conn, org, "updated@example.org")
        assert g.claim_admission_email(conn, org) is None
        assert g.resend_admission_email(conn, org) is True
        resend = g.claim_admission_email(conn, org)
        assert (resend["email_generation"], resend["email"]) == (1, "updated@example.org")
        conn.execute("UPDATE studio_free_grant_waitlist SET email_status = 'sent', emailed_at = now() "
                     "WHERE org_id = %s", (org,))
        assert g.resend_admission_email(conn, org) is False
        assert g.claim_admission_email(conn, org) is None
        conn.execute("UPDATE studio_credit_counters SET updated_at = now() - interval '24 hours' "
                     "WHERE namespace = 'studio_trial_resend' AND counter_key = %s", (str(org),))
        assert g.resend_admission_email(conn, org) is True
        assert g.claim_admission_email(conn, org)["email_generation"] == 2


def test_resend_survives_completion_of_inflight_admission_email(waitlist, ledger):
    g, conn, org = waitlist.grants, waitlist.conn, waitlist.org()
    g.admit_or_queue(conn, org, f"auth0|{ledger.tag}-inflight", daily_cap_usd=D("0.5"))
    assert g.admit_waitlisted(conn, daily_cap_usd=D("2")) == 1
    g.record_waitlist_email(conn, org, "resend@example.org")
    with conn.transaction(force_rollback=True):
        g.set_admission_emails_paused(conn, False)
        original = g.claim_admission_email(conn, org)
        assert original["email_generation"] == 0
        assert g.resend_admission_email(conn, org) is True
        assert not g.mark_emailed(conn, org, generation=0, attempted_at=original["email_attempted_at"])
        row = conn.execute("SELECT emailed_at, email_status, email_generation "
                           "FROM studio_free_grant_waitlist WHERE org_id = %s", (org,)).fetchone()
        assert row == {"emailed_at": None, "email_status": None, "email_generation": 1}
        resend = g.claim_admission_email(conn, org)
        assert resend["email_generation"] == 1
        # PostgreSQL now() is constant in this transaction, so generation alone distinguishes them.
        g.record_admission_email_failure(conn, org, generation=0, attempted_at=original["email_attempted_at"])
        assert not g.mark_emailed(conn, org, generation=0, attempted_at=original["email_attempted_at"])
        assert g.mark_emailed(conn, org, generation=1, attempted_at=resend["email_attempted_at"])


@pytest.fixture
def quote_client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from leaf_platform import studio_stripe_api as billing

    app = FastAPI()
    app.include_router(billing.router)
    org = uuid.uuid4()
    app.dependency_overrides[billing.get_org_id] = lambda: org
    monkeypatch.setenv("STUDIO_COST_QUOTE", "1")
    monkeypatch.setenv("LEAF_TURN_BUDGET_MAX_USD", "1")
    for name, value in (("ENABLED", "1"), ("DAILY_USD", "100"), ("OPENROUTER_SECRET_ID", "s")):
        monkeypatch.setenv(f"LEAF_STUDIO_FREE_GRANT_{name}", value)
    monkeypatch.setenv("LEAF_STUDIO_PROVIDER_MAX_USD", "0.5")
    monkeypatch.delenv("LEAF_STUDIO_FREE_GRANT_MODEL", raising=False)
    with TestClient(app) as client:
        yield client, org


def test_quote_gate_and_invalid_prices_precede_balance_reads(quote_client, monkeypatch):
    from leaf_platform import studio_stripe_api as billing

    client, _ = quote_client
    monkeypatch.setattr(billing.db, "connection", lambda: pytest.fail("unexpected ledger read"))
    path = "/studio/billing/quote"
    params = dict(model="claude-sonnet-5", input_tokens=1000, output_tokens=100)
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    monkeypatch.delenv("STUDIO_COST_QUOTE")
    assert client.get(path, params=params).status_code == 404
    monkeypatch.setenv("STUDIO_COST_QUOTE", "false")
    assert client.get(path).status_code == 404
    monkeypatch.setenv("STUDIO_COST_QUOTE", "true")
    for invalid in (dict(model="unknown"), dict(input_tokens=-1), dict(output_tokens=2_000_001)):
        assert client.get(path, params={**params, **invalid}).status_code == 422


def test_quote_payer_precedence_reads_only_authenticated_org(quote_client, monkeypatch):
    from contextlib import nullcontext
    import studio_paid_turns as paid
    from leaf_platform import pricebook, studio_free_grants as grants, studio_stripe, studio_stripe_api as billing

    client, org = quote_client
    other = str(uuid.uuid4())
    reads, state = [], {}
    monkeypatch.setattr(billing.db, "connection", nullcontext)
    monkeypatch.setattr(studio_stripe, "account_summary", lambda c, o: reads.append(o) or {"plan": state["plan"]})
    monkeypatch.setattr(paid, "_own_key_connected", lambda c, o, account: reads.append(o) or state["own"])
    monkeypatch.setattr(paid, "_any_open_grant_hold", lambda c, o: reads.append(o) or state["held"])
    # Leftover grant cents: never free_credit on a paid plan, never unused when exhausted.
    monkeypatch.setattr(grants, "budget_summary", lambda c, o: reads.append(o) or {
        "granted_usd": D(1), "remaining_usd": D(state["left"]), "exhausted": D(state["left"]) < D("0.05")})
    monkeypatch.setattr(pricebook, "load_pricebook", lambda: {"management_fee_pct": "15"})
    params = dict(model="claude-sonnet-5", input_tokens=1000, output_tokens=100, org_id=other)
    paid_band = {"low_usd": 0.003, "high_usd": 0.00345, "balance_after_usd": None}
    pinned = {"low_usd": 0.000182, "high_usd": 0.000182}  # deepseek-v4.1-flash, no fee
    for plan, own, left, held, expected in (
            ("studio_usage", False, "0.5", False, {**paid_band, "source": "stripe_plan"}),
            ("studio_byok", False, "0.5", False, {**paid_band, "source": "blocked"}),
            ("none", True, "0.5", False, {**paid_band, "source": "own_key"}),
            ("none", False, "0.5", False, {**pinned, "source": "free_credit", "balance_after_usd": 0.499818}),
            ("none", False, "0.01", True, {**pinned, "source": "free_credit_held", "balance_after_usd": 0.01}),
            ("none", False, "0", False, {**pinned, "source": "free_credit_exhausted", "balance_after_usd": 0})):
        state.update(plan=plan, own=own, left=left, held=held)
        reads.clear()
        response = client.get("/studio/billing/quote", params=params, headers={"X-Org-Id": other})
        assert set(reads) == {org} and response.json() == expected, (plan, own, left)
    assert client.get("/studio/billing/quote", params={**params, "model": paid.DEFAULT_FREE_GRANT_MODEL}).json() == {
        **pinned, "source": "free_credit_exhausted", "balance_after_usd": 0}


def test_quote_preserves_balance_and_open_hold(ledger, grant_key, quote_client, monkeypatch):
    from leaf_platform import pricebook, studio_free_grants as grants

    client, org = quote_client
    conn = ledger.conn
    monkeypatch.setattr(grants, "DAILY_CAP_KEY", ledger.cap("free_grant_day"))
    monkeypatch.setattr(pricebook, "load_pricebook", lambda: {"management_fee_pct": "15"})
    grants.ensure_free_grant(conn, org, f"auth0|{ledger.tag}")
    grants.reserve_grant_turn(conn, org, turn_ref=ledger.ref("quote"),
                              cap_usd=D("0.25"), daily_cap_usd=D("999999"))
    before = grants.budget_summary(conn, org)
    assert before["remaining_usd"] == D("0.75")

    def holds():
        rows = conn.execute("SELECT * FROM studio_credit_holds WHERE principal_kind = 'org' "
                            "AND principal_id = %s", (grants.principal(org).id,)).fetchall()
        conn.commit()
        return rows

    original = holds()
    assert len(original) == 1
    params = dict(model="claude-sonnet-5", input_tokens=100_000, output_tokens=0)
    response = client.get("/studio/billing/quote", params=params)
    assert response.json() == {"low_usd": 0.014, "high_usd": 0.014,
                               "source": "free_credit", "balance_after_usd": 0.736}
    params["output_tokens"] = 2_000_000  # capped at the 0.5 provider max
    response = client.get("/studio/billing/quote", params=params)
    assert response.json() == {"low_usd": 0.5, "high_usd": 0.5,
                               "source": "free_credit", "balance_after_usd": 0.25}
    assert grants.budget_summary(conn, org) == before
    assert holds() == original


# --------------------------------------------------------------------------- #
# Local-model turns (LocalLink, DESIGN 3.8 and A1): $0 credit, one usage row
# --------------------------------------------------------------------------- #
DEVICE = "0f8fd2a4-5c1e-4a43-9d1e-2b0c7d6e9a11"
LOCAL_COLUMNS = ("SELECT turn_ref, principal_kind, provider, device_id::text AS device_id, model, "
                 "prompt_tokens, completion_tokens, duration_ms, outcome, credit_usd "
                 "FROM studio_local_usage_events WHERE turn_ref LIKE %s ORDER BY turn_ref")


def _local(conn, principal, turn_ref, **overrides):
    args = dict(turn_ref=turn_ref, device_id=DEVICE, model="qwen3-coder:30b", prompt_tokens=120,
                completion_tokens=45, duration_ms=2100, outcome="completed")
    return credits.record_local_usage(conn, principal, **{**args, **overrides})


def test_local_usage_inputs_fail_closed_and_busy_writes_no_row():
    org = credits.Principal("org", "o-local")
    for bad in ({"prompt_tokens": 1.0}, {"prompt_tokens": True}, {"completion_tokens": -1},
                {"completion_tokens": "45"}, {"duration_ms": 1.5}, {"duration_ms": -1},
                {"device_id": "not-a-uuid"}, {"device_id": 7}, {"model": ""}, {"model": "../x"},
                {"model": "m odel"}, {"outcome": "busy"}, {"turn_ref": ""}):
        with pytest.raises(ValueError):
            _local(None, org, **{"turn_ref": "t", **bad})  # conn=None: refused before any query
    # Invariant 5: the one-local-turn cap refuses before the model, so it is not a turn.
    assert credits.local_turn_outcome("local_turn_busy") is None
    assert credits.local_turn_outcome(None) == "completed"
    for code in ("local_model_unavailable", "first_token_timeout", "local_device_forbidden",
                 "route_mismatch"):
        assert credits.local_turn_outcome(code) == "failed"


def test_local_turn_is_free_with_no_credit_and_writes_exactly_one_usage_row(ledger):
    conn = ledger.conn
    lite = credits.Principal("org", f"o-{uuid.uuid4().hex}")
    credits.ensure_account(conn, lite, granted_usd=D("0"))
    assert credits.reserve(conn, lite, turn_ref=ledger.ref("hosted")).reason == "insufficient_credit"
    done = _local(conn, lite, ledger.ref("local-1"))
    assert (done.credit_usd, done.replayed) == (D("0"), False)
    # No account at all and no usage chunk: still recorded, tokens NULL (never estimated).
    _local(conn, credits.Principal("org", f"o-{uuid.uuid4().hex}"), ledger.ref("local-2"),
           prompt_tokens=None, completion_tokens=None, outcome="failed")
    rows = conn.execute(LOCAL_COLUMNS, (ledger.ref("local-%"),)).fetchall()
    conn.commit()
    base = {"principal_kind": "org", "provider": "local_device", "device_id": DEVICE,
            "model": "qwen3-coder:30b", "duration_ms": 2100, "credit_usd": D("0")}
    assert rows == [
        {**base, "turn_ref": ledger.ref("local-1"), "prompt_tokens": 120,
         "completion_tokens": 45, "outcome": "completed"},
        {**base, "turn_ref": ledger.ref("local-2"), "prompt_tokens": None,
         "completion_tokens": None, "outcome": "failed"}]
    # Invariant 1: no hold, no debit, no daily cap charge, no hosted usage event.
    assert one(conn, "SELECT count(*) AS n FROM studio_credit_holds WHERE principal_id = %s",
               (lite.id,))["n"] == 0
    assert one(conn, "SELECT settled_usd FROM studio_credit_accounts WHERE principal_id = %s",
               (lite.id,))["settled_usd"] == D("0")
    assert one(conn, "SELECT count(*) AS n FROM studio_usage_events WHERE turn_ref LIKE %s",
               (ledger.ref("%"),))["n"] == 0
    assert ledger.counters() == {}
    # Invariant 6: repeating the write for the same turn_ref writes nothing new.
    again = _local(conn, lite, ledger.ref("local-1"), prompt_tokens=999, duration_ms=1)
    assert again.replayed and again.event_id == done.event_id
    assert (again.prompt_tokens, again.duration_ms) == (120, 2100)
    with pytest.raises(ValueError):
        _local(conn, credits.Principal("org", f"o-{uuid.uuid4().hex}"), ledger.ref("local-1"))
    assert len(conn.execute(LOCAL_COLUMNS, (ledger.ref("local-1"),)).fetchall()) == 1
    conn.commit()


def test_credit_model_fallback_is_a_new_hosted_turn_never_the_zero_cost_path(ledger):
    conn = ledger.conn
    org = credits.Principal("org", f"o-{uuid.uuid4().hex}")
    _local(conn, org, ledger.ref("local"), outcome="failed")
    # Invariant 4: the fallback reserves like any hosted turn; the local turn lent it nothing.
    assert credits.reserve(conn, org, turn_ref=ledger.ref("fallback")).reason == (
        "insufficient_credit")
    credits.ensure_account(conn, org, granted_usd=D("1"))
    hold = credits.reserve(conn, org, turn_ref=ledger.ref("fallback"), payer="leaf_usage",
                           max_hold_usd=D("0.5"))
    assert isinstance(hold, credits.Hold) and hold.amount_usd == D("0.5")
    with pytest.raises(ValueError):
        _local(conn, org, ledger.ref("fallback"))
    assert credits.settle(conn, hold.hold_id, usage_usd=D("0.2")).charged_usd == D("0.2")
    with pytest.raises(ValueError):
        _local(conn, org, ledger.ref("fallback"))
    assert conn.execute(LOCAL_COLUMNS, (ledger.ref("fallback"),)).fetchall() == []
    conn.commit()


def test_local_route_refusal_settles_the_grant_hold_at_zero_and_frees_the_principal(
        ledger, grant_key, monkeypatch):
    """S5e: a hosted-marked grant turn the harness refused before any model call
    (route_mismatch, local_turn_busy, ...) with no reported tokens or spend is
    settled ``no_model`` by the server (server/studio_paid_turns.grant_outcome):
    $0, every daily cap charge released, the principal free for its next hold.
    The same code WITH reported tokens settles ``unknown``: the full hold, cap kept."""
    from leaf_platform import studio_free_grants as grants

    monkeypatch.setattr(grants, "DAILY_CAP_KEY", ledger.cap("free_grant_day"))
    conn, org = ledger.conn, uuid.uuid4()
    grants.ensure_free_grant(conn, org, f"auth0|{ledger.tag}")
    cap, daily = D("0.40"), D("999999")

    def reserve(name):
        hold = grants.reserve_grant_turn(conn, org, turn_ref=ledger.ref(name), cap_usd=cap,
                                         daily_cap_usd=daily)
        assert isinstance(hold, credits.Hold), hold
        return hold

    refused = reserve("route-mismatch")
    assert ledger.counters() == {"free_grant_day": 400000}
    # A second hold is refused while the first is open (one hold per principal).
    assert grants.reserve_grant_turn(conn, org, turn_ref=ledger.ref("blocked"), cap_usd=cap,
                                     daily_cap_usd=daily).reason == "turn_in_progress"
    done = grants.settle_grant_turn(conn, refused.hold_id, outcome="no_model", cost_usd=0)
    assert done == credits.Settlement(refused.hold_id, refused.turn_ref, D("0.40"), D("0"),
                                      D("0.40"), "turn_usage", "leaf_usage", False)
    assert ledger.counters() == {"free_grant_day": 0}
    assert _settled(conn, grants.principal(org)) == D("0")
    assert grants.budget_summary(conn, org)["remaining_usd"] == D("1")
    assert one(conn, "SELECT usd, source FROM studio_usage_events WHERE turn_ref = %s",
               (refused.turn_ref,)) == {"usd": D("0"), "source": "turn_usage"}

    # The principal is free: the next turn holds the full cap again.
    tokens = reserve("route-mismatch-with-tokens")
    assert tokens.amount_usd == D("0.40")
    done = grants.settle_grant_turn(conn, tokens.hold_id, outcome="unknown", cost_usd=None)
    assert (done.charged_usd, done.released_usd, done.source) == (D("0.40"), D("0"), "full_hold")
    assert ledger.counters() == {"free_grant_day": 400000}
    assert grants.budget_summary(conn, org)["remaining_usd"] == D("0.60")
