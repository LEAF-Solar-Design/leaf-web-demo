"""
Billing plan→tier mapping gate (contract/BILLING.md §2-§4).

Two duties:

  1. PARITY / DRIFT — server/billing_tiers.py is the canonical mapping; the
     Auth0 Post-Login Action carries a hand-pasted JS copy. These tests parse
     the JS and fail the moment the copies disagree, because an Action drift
     ships silently (dashboard re-paste is manual, docs/runbooks/
     auth0-post-login-paste.md).
  2. SEMANTICS — derive_tier() implements the Action's exact rules: plan
     lookup with DEFAULT_TIER fallback, explicit-lapse override to restricted,
     legacy-absent fields left intact, outputs always inside CLAIM_TIERS.

Run:  cd server && python -m pytest tests/test_billing_tiers.py -q
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from decimal import Decimal
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock
import uuid
from uuid import uuid4
from starlette.requests import Request
import sys
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import billing_tiers as bt  # noqa: E402


# --------------------------------------------------------------------------- #
# parity with the hand-pasted Auth0 Action
# --------------------------------------------------------------------------- #
def test_plan_tier_matches_action_js():
    action = bt.load_action_billing_constants()
    assert action["PLAN_TIER"] == bt.PLAN_TIER, (
        "PLAN_TIER drift between server/billing_tiers.py and the Auth0 Action JS — "
        "update both, then re-paste the Action (docs/runbooks/auth0-post-login-paste.md)"
    )


def test_default_tier_matches_action_js():
    action = bt.load_action_billing_constants()
    assert action["DEFAULT_TIER"] == bt.DEFAULT_TIER


def test_lapsed_statuses_match_action_js():
    action = bt.load_action_billing_constants()
    assert action["LAPSED_STATUSES"] == bt.LAPSED_STATUSES


def test_action_claim_ns_matches_server_default():
    import auth
    action = bt.load_action_billing_constants()
    assert action["CLAIM_NS"] == auth.DEFAULT_CLAIM_NS == "https://leafdesign.ai/"


def test_mapping_values_stay_inside_claim_tiers():
    assert set(bt.PLAN_TIER.values()) <= bt.CLAIM_TIERS
    assert bt.DEFAULT_TIER in bt.CLAIM_TIERS
    assert bt.RESTRICTED_TIER in bt.CLAIM_TIERS


# --------------------------------------------------------------------------- #
# derive_tier semantics
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("plan,expected", [
    ("free", "hosted_free"),
    ("starter", "hosted_starter"),
    ("basic", "hosted_starter"),
    ("trial", "hosted_starter"),
    ("pro", "hosted_pro"),
    ("monthly", "hosted_pro"),
    ("yearly", "hosted_pro"),
    ("single_monthly", "hosted_pro"),
    ("single_yearly", "hosted_pro"),
    ("team_monthly", "hosted_pro"),
    ("team_yearly", "hosted_pro"),
    ("team", "hosted_pro"),
    ("business", "hosted_pro"),
    ("enterprise", "self_hosted"),
    ("self_hosted", "self_hosted"),
])
def test_plan_mapping(plan, expected):
    assert bt.derive_tier(plan) == expected


def test_unknown_or_absent_plan_defaults_not_restricted():
    assert bt.derive_tier("brand-new-plan") == bt.DEFAULT_TIER
    assert bt.derive_tier("") == bt.DEFAULT_TIER
    assert bt.derive_tier(None) == bt.DEFAULT_TIER


def test_free_tier_and_unknown_plan_default():
    assert bt.derive_tier("free") == "hosted_free"
    assert bt.derive_tier("brand-new-plan") == "hosted_starter"


def test_hosted_free_entitlements_match_hosted_starter():
    import entitlements

    assert entitlements.entitlements_for("hosted_free") == entitlements.entitlements_for("hosted_starter")


def test_hosted_free_daily_run_limit_matches_hosted_starter():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "leaf_usage_billing_tiers", SERVER_DIR.parent / "da" / "usage.py",
    )
    usage = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(usage)
    assert usage.daily_run_limit_for("hosted_free") == usage.daily_run_limit_for("hosted_starter")


def test_plan_lookup_is_case_insensitive():
    assert bt.derive_tier("PRO") == "hosted_pro"
    assert bt.derive_tier("  Enterprise  ") == "self_hosted"


def test_explicit_inactive_overrides_plan():
    assert bt.derive_tier("pro", subscription_active=False) == "restricted"
    assert bt.derive_tier("enterprise", subscription_active=False) == "restricted"


@pytest.mark.parametrize("status", sorted(bt.LAPSED_STATUSES))
def test_lapsed_status_overrides_plan(status):
    assert bt.derive_tier("pro", subscription_active=True,
                          subscription_status=status) == "restricted"


def test_past_due_is_grace_not_lapse():
    # past_due alone does NOT force restricted at the mapping layer — the grace
    # window is driven by leaf_website flipping subscription_active=false
    # (contract/BILLING.md §4).
    assert bt.derive_tier("pro", subscription_status="past_due") == "hosted_pro"


def test_legacy_absent_fields_leave_plan_tier_intact():
    assert bt.derive_tier("pro") == "hosted_pro"
    assert bt.derive_tier("pro", None, None) == "hosted_pro"


def test_active_subscription_unaffected():
    assert bt.derive_tier("pro", subscription_active=True,
                          subscription_status="active") == "hosted_pro"


def test_outputs_always_claim_tiers():
    cases = [
        ("pro", True, "active"), ("weird", None, None), (None, False, None),
        ("enterprise", True, "canceled"), ("monthly", None, "past_due"),
    ]
    for plan, active, status in cases:
        assert bt.derive_tier(plan, active, status) in bt.CLAIM_TIERS


@pytest.mark.parametrize("plan", ["studio_byok", "studio_usage"])
@pytest.mark.parametrize("base", ["hosted_free", "hosted_starter"])
def test_paid_studio_access_is_separate_from_the_login_mapping(plan, base):
    assert bt.studio_tier(base, plan, "active", 1) == "hosted_pro"
    assert bt.derive_tier(plan) == bt.DEFAULT_TIER
    for status in ("inactive", "past_due", "canceled", "trialing", None):
        assert bt.studio_tier(base, plan, status, 1) == base
    for count in (0, -1, True, "1", None):
        assert bt.studio_tier(base, plan, "active", count) == base
    assert bt.studio_tier(base, "none", "active", 1) == base
    for other in bt.TIER_VOCABULARY - bt.STUDIO_BASE_TIERS:
        assert bt.studio_tier(other, plan, "active", 1) == other


# Full Studio workspace access and paid dispatch.
import auth  # noqa: E402
import deps  # noqa: E402
import entitlements  # noqa: E402
import platform_link  # noqa: E402
import tenancy  # noqa: E402
import studio_paid_turns as paid  # noqa: E402


@pytest.fixture
def workspace(monkeypatch):
    # Execute the production join over a small relational fixture. Only the
    # PostgreSQL placeholder syntax changes for SQLite.
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE orgs(org_id TEXT, tier TEXT, status TEXT, account_class TEXT);
        CREATE TABLE identity_bindings(platform_tenant_id TEXT, external_subject TEXT,
                                       external_authority TEXT, status TEXT);
        CREATE TABLE studio_accounts(org_id TEXT, plan TEXT, status TEXT, subscription_paid_count INTEGER);
    """)
    org = str(uuid.uuid4())
    subject = "auth0|studio-member"
    db.execute("INSERT INTO orgs VALUES (?, 'hosted_starter', 'active', 'customer')", (org,))
    db.execute("INSERT INTO identity_bindings VALUES (?, ?, 'auth0', 'active')", (org, subject))

    @contextmanager
    def cursor():
        cur = db.cursor()
        try:
            yield SimpleNamespace(execute=lambda sql, args: cur.execute(sql.replace("%s", "?"), args),
                                  fetchone=cur.fetchone)
        finally:
            cur.close()

    def binding(authority, actor):
        row = db.execute("SELECT * FROM identity_bindings WHERE external_authority=? "
                         "AND external_subject=? AND status='active'", (authority, actor)).fetchone()
        return SimpleNamespace(**row) if row else None

    def get_org(org_id):
        row = db.execute("SELECT * FROM orgs WHERE org_id=?", (org_id,)).fetchone()
        return SimpleNamespace(**row) if row else None

    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_ENTITLEMENTS_FILE", str(SERVER_DIR / "entitlements.json"))
    monkeypatch.setattr(platform_link, "platform_db", lambda: SimpleNamespace(cursor=cursor))
    monkeypatch.setattr(platform_link, "platform_store", lambda: SimpleNamespace(
        resolve_active_identity_binding=binding, get_org=get_org))
    monkeypatch.setattr(tenancy, "get_store", lambda: SimpleNamespace(resolve_workspace=lambda _: None))
    monkeypatch.setattr(auth, "verify_platform_token", lambda _: {
        "sub": subject, auth.claim_ns() + "tenant_id": org, auth.claim_ns() + "tier": "hosted_pro",
    })
    request = Request({"type": "http", "method": "GET", "path": "/api/entitlements",
                       "headers": [(b"authorization", b"Bearer fixture")]})
    try:
        yield db, deps.require_tenant(request, x_dispatch_secret=None, x_guest_session=None)
    finally:
        db.close()


@pytest.mark.parametrize("plan", ["studio_byok", "studio_usage"])
def test_paid_studio_policy_rechecks_workspace_and_preserves_identity(workspace, plan):
    from routers.tools import get_entitlements

    db, tenant = workspace
    assert tenant.authority_resolved and tenant.tier == "hosted_starter"
    # A paid account in a different workspace cannot unlock this one.
    db.execute("INSERT INTO studio_accounts VALUES (?, ?, 'active', 1)", (str(uuid.uuid4()), plan))
    assert entitlements.resolve_studio_tier(tenant) == tenant.tier
    db.execute("INSERT INTO studio_accounts VALUES (?, ?, 'active', 0)", (str(tenant), plan))
    assert entitlements.resolve_studio_tier(tenant) == tenant.tier
    db.execute("UPDATE studio_accounts SET subscription_paid_count=1")
    view = get_entitlements(tenant)
    assert view["tier"] == "hosted_pro"
    assert view["entitlements"]["solve"] and view["entitlements"]["deploy"]
    assert not view["entitlements"]["platform_customize"]
    assert entitlements.resolve_tier(tenant) == "hosted_starter"
    assert entitlements.resolve_tool_tier(tenant, "run_write") == tenant.tier
    assert entitlements.resolve_tool_tier(tenant, "solve") == "hosted_pro"
    dispatch = deps.TenantContext(str(tenant), tier=tenant.tier, backedge=True)
    assert entitlements.resolve_studio_tier(dispatch) == tenant.tier
    dispatch.subject = tenant.subject
    assert entitlements.resolve_studio_tier(dispatch) == "hosted_pro"
    db.execute("UPDATE studio_accounts SET status='past_due'")
    assert entitlements.resolve_studio_tier(tenant) == tenant.tier
    db.execute("UPDATE studio_accounts SET status='active'")
    db.execute("UPDATE identity_bindings SET status='revoked'")
    assert entitlements.resolve_studio_tier(dispatch) == tenant.tier
    assert not get_entitlements(tenant)["entitlements"]["solve"]


def test_studio_access_requires_current_customer_authority(workspace):
    db, tenant = workspace
    db.execute("INSERT INTO studio_accounts VALUES (?, 'studio_usage', 'active', 1)", (str(tenant),))
    assert entitlements.resolve_studio_tier(tenant) == "hosted_pro"
    db.execute("UPDATE orgs SET account_class='demo'")
    assert entitlements.resolve_studio_tier(tenant) == tenant.tier
    db.execute("UPDATE orgs SET account_class='customer', tier='restricted'")
    assert entitlements.resolve_studio_tier(tenant) == tenant.tier
    db.execute("UPDATE orgs SET tier='hosted_starter', status='offboarded'")
    assert entitlements.resolve_studio_tier(tenant) == tenant.tier
    db.execute("UPDATE orgs SET status='active'")
    db.execute("DROP TABLE studio_accounts")
    assert entitlements.resolve_studio_tier(tenant) == tenant.tier


@pytest.fixture
def ledger(monkeypatch):
    org = str(uuid4())
    conn = object()
    stripe = Mock(USAGE_THRESHOLD_USD=Decimal("20"))
    stripe.account_summary.return_value = dict(
        plan="studio_usage", subscription_paid_count=1, unbilled_usd="0")
    stripe.sync_usage_grant.return_value = SimpleNamespace(
        allowed=True, headroom_usd=Decimal("0.3"))
    credits = Mock(Refusal=type("Refusal", (), {}), DEFAULT_MIN_USD=Decimal(".05"))
    credits.reserve.return_value = SimpleNamespace(amount_usd=Decimal(".2"), hold_id=uuid4())
    monkeypatch.setitem(sys.modules, "leaf_platform", SimpleNamespace(
        studio_stripe=stripe, studio_credits=credits))
    monkeypatch.setattr(paid.platform_link, "platform_db",
                        lambda: SimpleNamespace(connection=lambda: nullcontext(conn)))
    monkeypatch.setattr(paid.deps, "auth_live", lambda: True)
    monkeypatch.setattr(paid.deps, "resolve_active_platform_tenant_authority",
                        lambda subject: (org, "hosted_free"))
    return org, credits, stripe


def test_paid_turn_uses_reported_cost_only(ledger):
    org, credits, stripe = ledger
    turn = paid.reserve_turn(org, "user", {}, "turn", Decimal(".2000009"), None)
    assert credits.reserve.call_args.kwargs["max_hold_usd"] == Decimal(".2")
    assert credits.reserve.call_args.kwargs["payer"] == "leaf_usage"
    assert turn.budget == Decimal(".2")
    turn.finish({"total_cost_usd": .19, "reported_cost_usd": .1234569})
    assert credits.settle.call_args.kwargs["usage_usd"] == Decimal(".123456")
    stripe.maybe_invoice_unbilled_usage.assert_not_called()


@pytest.mark.parametrize("value", [None, True, "1", -1, float("nan"), float("inf")])
def test_estimate_is_never_billed(ledger, value):
    org, credits, stripe = ledger
    turn = paid.reserve_turn(org, "user", {}, "turn", Decimal("1"), None)
    assert credits.reserve.call_args.kwargs["max_hold_usd"] == Decimal(".3")
    turn.finish({"reported_cost_usd": value, "total_cost_usd": .4})
    assert credits.settle.call_args.kwargs["usage_usd"] is None


def test_workspace_and_payer(ledger):
    org, credits, stripe = ledger
    def start(grant=None, workspace=org):
        return paid.reserve_turn(org, "user", {"org_id": workspace}, "turn", Decimal("1"), grant)
    assert start(object()) is None
    stripe.account_summary.assert_not_called()
    with pytest.raises(paid.PaymentRequired):
        start(workspace=str(uuid4()))
    stripe.sync_usage_grant.return_value.allowed = False
    with pytest.raises(paid.PaymentRequired):
        start()
    stripe.account_summary.return_value["plan"] = "studio_byok"
    with pytest.raises(paid.PaymentRequired):
        start()
    stripe.account_summary.return_value["plan"] = "none"
    assert start() is None
    credits.reserve.assert_not_called()


# --------------------------------------------------------------------------- #
# Studio Lite $1 free AI grant (money path): precedence, reserve, settle
# --------------------------------------------------------------------------- #
GRANT_ENV = {
    "LEAF_STUDIO_FREE_GRANT_ENABLED": "1",
    "LEAF_STUDIO_FREE_GRANT_DAILY_USD": "25",
    "LEAF_STUDIO_PROVIDER_MAX_USD": "0.5",
    "LEAF_STUDIO_FREE_GRANT_OPENROUTER_SECRET_ID": "leaf-staging/studio-openrouter-key",
}
PLATFORM_KEY = "sk-or-v1-" + "p" * 48
SUBJECT = "auth0|grant-member"


def _refusal(credits, reason):
    refusal = credits.Refusal()
    refusal.reason = reason
    return refusal


RESET = datetime(2026, 12, 15, tzinfo=timezone.utc)
QUEUED = datetime(2026, 12, 14, 20, 25, 7, 123456, tzinfo=timezone.utc)


def _admission(state="granted", **fields):
    values = dict(state=state, granted_usd=Decimal("1.000000") if state == "granted"
                  else Decimal("0"), headroom_usd=Decimal("25"), resets_at=RESET,
                  position=None, queued_at=None, admits_at=None, notice=None)
    if state == "waitlisted":
        values.update(position=3, queued_at=QUEUED, admits_at=RESET)
    values.update(fields)
    return SimpleNamespace(**values)


@pytest.fixture
def grant_ledger(ledger, monkeypatch):
    org, credits, stripe = ledger
    for name, value in GRANT_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("LEAF_STUDIO_FREE_GRANT_MODEL", raising=False)
    stripe.account_summary.return_value["plan"] = "none"
    stripe.load_secret.return_value = PLATFORM_KEY
    grants = Mock()
    grants.ensure_free_grant.return_value = Decimal("1.000000")
    grants.admit_or_queue.return_value = _admission()
    grants.note_daily_cap_reached.return_value = None
    grants.reserve_grant_turn.return_value = SimpleNamespace(
        hold_id=uuid4(), amount_usd=Decimal("0.5"))
    grants.settle_grant_turn.return_value = SimpleNamespace(
        replayed=False, charged_usd=Decimal("0.1"))
    openrouter = Mock()
    openrouter.byok_enabled.return_value = True
    openrouter.get_key_status.return_value = {"configured": False}
    anthropic = Mock()
    anthropic.get_key_status.return_value = {"configured": False}
    monkeypatch.setitem(sys.modules, "leaf_platform", SimpleNamespace(
        studio_stripe=stripe, studio_credits=credits, studio_free_grants=grants,
        studio_openrouter_byok=openrouter, studio_byok=anthropic))
    return SimpleNamespace(org=org, credits=credits, stripe=stripe, grants=grants,
                           openrouter=openrouter, anthropic=anthropic)


@pytest.fixture
def start_grant(grant_ledger):
    def start(budget="2", subject=SUBJECT, grant=None, session=None):
        return paid.reserve_turn(grant_ledger.org, subject, session or {}, "turn-1",
                                 Decimal(budget), grant)
    return start


def test_free_grant_precedence_never_reserves_for_byok_or_paid(grant_ledger, start_grant):
    g = grant_ledger
    # Anthropic BYOK grant: no Leaf money, nothing read.
    assert start_grant(grant=object()) is None
    # OpenRouter BYOK connected: its own key rides the header path.
    g.openrouter.get_key_status.return_value = {"configured": True}
    assert start_grant() is None
    g.grants.reserve_grant_turn.assert_not_called()
    g.grants.admit_or_queue.assert_not_called()  # own key: admission is never touched
    g.openrouter.get_key_status.return_value = {"configured": False}
    # Stripe usage plan: the existing paid path, unchanged.
    g.stripe.account_summary.return_value["plan"] = "studio_usage"
    turn = start_grant()
    assert isinstance(turn, paid.PaidTurn)
    g.grants.reserve_grant_turn.assert_not_called()
    g.stripe.account_summary.return_value["plan"] = "none"
    # Not a signed-in member of this org, or a guest: no Leaf money.
    assert start_grant(session={"org_id": str(uuid4())}) is None
    assert start_grant(subject="guest-0123456789abcdef") is None
    g.grants.reserve_grant_turn.assert_not_called()


def test_free_grant_disabled_keeps_plan_none_unmetered(grant_ledger, start_grant, monkeypatch):
    for value in (None, "0", "true", ""):
        if value is None:
            monkeypatch.delenv("LEAF_STUDIO_FREE_GRANT_ENABLED", raising=False)
        else:
            monkeypatch.setenv("LEAF_STUDIO_FREE_GRANT_ENABLED", value)
        assert start_grant() is None
    grant_ledger.grants.admit_or_queue.assert_not_called()
    grant_ledger.credits.reserve.assert_not_called()


def test_free_grant_reserve_caps_and_carries_the_key_only_while_held(grant_ledger, start_grant):
    g = grant_ledger
    turn = start_grant("2")
    assert isinstance(turn, paid.GrantTurn)
    kwargs = g.grants.reserve_grant_turn.call_args.kwargs
    assert kwargs["cap_usd"] == Decimal("0.5")  # min(budget, provider max)
    assert kwargs["daily_cap_usd"] == Decimal("25")
    assert kwargs["turn_ref"] == f"free_grant:{g.org}:turn-1"
    # The grant is admitted for the VERIFIED subject of this org only.
    admitted = g.grants.admit_or_queue.call_args
    assert admitted.args[1] == uuid.UUID(g.org) and admitted.args[2] == SUBJECT
    assert admitted.kwargs["daily_cap_usd"] == Decimal("25")
    assert turn.model == "deepseek/deepseek-v4.1-flash"
    assert turn.gateway_headers() == {"X-Leaf-Gateway-Key": PLATFORM_KEY}
    assert PLATFORM_KEY not in repr(turn)
    g.credits.reserve.assert_not_called()
    start_grant("0.2")
    assert g.grants.reserve_grant_turn.call_args.kwargs["cap_usd"] == Decimal("0.2")
    turn.finish({"total_cost_usd": 0.1, "cost_source": "provider"})
    assert turn.gateway_headers() == {}


@pytest.mark.parametrize("reason,status,code,retryable", [
    ("insufficient_credit", 402, "ai_free_credit_used", False),
    ("turn_in_progress", 409, "turn_in_progress", True),
    ("daily_cap", 503, "ai_free_grant_paused", True),
    ("something_new", 503, "INTERNAL", True),
])
def test_free_grant_refusals_map_to_402_409_503(grant_ledger, start_grant,
                                                 reason, status, code, retryable):
    grant_ledger.grants.reserve_grant_turn.return_value = _refusal(grant_ledger.credits, reason)
    with pytest.raises(paid.GrantRefused) as refused:
        start_grant()
    assert (refused.value.status_code, refused.value.error_code,
            refused.value.retryable) == (status, code, retryable)
    if status == 402:
        assert refused.value.extra == {"granted_usd": 1.0, "connect_ai_required": True}
    if reason == "daily_cap":
        # A started account on a spent day: paused until the next 00:00 UTC reset.
        assert refused.value.extra == {"resumes_at": "2026-12-15T00:00:00Z"}
        grant_ledger.grants.note_daily_cap_reached.assert_called_once()


def test_free_grant_waitlisted_turn_answers_402_and_never_loads_the_key(grant_ledger,
                                                                       start_grant, caplog,
                                                                       monkeypatch):
    """Money invariant (S4): a new account past the daily cap is queued, gets 402
    ai_free_grant_waitlisted with its waitlist object, and nothing reserves or
    loads Leaf's platform key. The day's first queueing alarms once."""
    g = grant_ledger
    capture = Mock()
    monkeypatch.setattr(paid, "_capture_waitlist_email", capture)
    g.grants.admit_or_queue.return_value = _admission(
        "waitlisted", headroom_usd=Decimal("0.4"),
        notice={"day": "2026-12-14", "spent_usd": Decimal("24.6"), "waitlist_count": 3})
    with caplog.at_level("ERROR", logger=paid.log.name):
        with pytest.raises(paid.GrantRefused) as refused:
            start_grant()
    value = refused.value
    capture.assert_called_once()
    assert capture.call_args.args[1:] == (uuid.UUID(str(g.org)), SUBJECT)
    assert (value.status_code, value.error_code, value.retryable) == (
        402, "ai_free_grant_waitlisted", False)
    assert value.extra == {"connect_ai_required": True, "waitlist": {
        "position": 3, "queued_at": "2026-12-14T20:25:07Z", "admits_at": "2026-12-15T00:00:00Z"}}
    g.grants.reserve_grant_turn.assert_not_called()
    g.stripe.load_secret.assert_not_called()
    assert "free_grant_daily_cap_reached" in caplog.text and SUBJECT not in caplog.text
    body = json.loads(paid.free_credit_used_response(value).body)
    assert body["error"]["error_code"] == "ai_free_grant_waitlisted"
    assert body["waitlist"]["position"] == 3 and body["connect_ai_required"] is True
    # Admission contention is a retryable 503, never a 402.
    g.grants.admit_or_queue.side_effect = RuntimeError("serialization retries exhausted")
    with pytest.raises(paid.GrantRefused) as busy:
        start_grant()
    assert (busy.value.status_code, busy.value.retryable) == (503, True)


def test_free_grant_waitlisted_author_call_answers_402(grant_ledger, monkeypatch):
    g = grant_ledger
    monkeypatch.setattr(paid, "_free_grant_org", lambda _c, _o: True)
    monkeypatch.setattr(paid, "_any_open_grant_hold", lambda _c, _o: False)
    g.grants.budget_summary.return_value = {
        "granted_usd": Decimal("0"), "remaining_usd": Decimal("0"), "exhausted": True,
        "waitlist": {"position": 2, "queued_at": QUEUED, "admits_at": RESET}}
    with pytest.raises(paid.GrantRefused) as refused:
        paid.author_grant(g.org, None, None)
    assert (refused.value.status_code, refused.value.error_code) == (
        402, "ai_free_grant_waitlisted")
    assert refused.value.extra["waitlist"] == {
        "position": 2, "queued_at": "2026-12-14T20:25:07Z", "admits_at": "2026-12-15T00:00:00Z"}
    # Not queued: the used-up grant answer is unchanged.
    g.grants.budget_summary.return_value = {
        "granted_usd": Decimal("1"), "remaining_usd": Decimal("0"), "exhausted": True}
    with pytest.raises(paid.GrantRefused) as used:
        paid.author_grant(g.org, None, None)
    assert used.value.error_code == "ai_free_credit_used"


def test_free_grant_failures_refuse_uncharged_and_never_402(grant_ledger, start_grant,
                                                            monkeypatch):
    g = grant_ledger
    g.grants.reserve_grant_turn.side_effect = RuntimeError("serialization retries exhausted")
    with pytest.raises(paid.GrantRefused) as refused:
        start_grant()
    assert (refused.value.status_code, refused.value.retryable) == (503, True)  # R2
    g.grants.reserve_grant_turn.side_effect = None
    g.grants.reserve_grant_turn.reset_mock()

    def refused_status(**env):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        with pytest.raises(paid.GrantRefused) as exc:
            start_grant()
        for name in env:
            monkeypatch.setenv(name, GRANT_ENV.get(name, ""))
        return exc.value.status_code

    g.stripe.load_secret.return_value = ""  # secret load failure
    assert refused_status() == 503
    g.stripe.load_secret.return_value = "not-an-openrouter-key"
    assert refused_status() == 503
    g.stripe.load_secret.return_value = PLATFORM_KEY
    assert refused_status(LEAF_STUDIO_PROVIDER_MAX_USD="0.04") == 503  # R4
    assert refused_status(LEAF_STUDIO_FREE_GRANT_DAILY_USD="") == 503
    assert refused_status(LEAF_STUDIO_FREE_GRANT_OPENROUTER_SECRET_ID="") == 503
    assert refused_status(LEAF_STUDIO_FREE_GRANT_MODEL="Not A Model") == 503
    g.openrouter.get_key_status.side_effect = RuntimeError("vault down")
    assert refused_status() == 503
    g.openrouter.get_key_status.side_effect = None
    with pytest.raises(paid.GrantRefused) as small:
        start_grant("0.01")
    assert small.value.status_code == 422
    g.grants.reserve_grant_turn.assert_not_called()


@pytest.mark.parametrize("usage,error_code,no_model,outcome,cost", [
    ({"total_cost_usd": 0.12, "cost_source": "provider"}, None, False, "metered", 0.12),
    ({"total_cost_usd": 0.07, "cost_source": "estimated"}, None, False, "metered", 0.07),
    ({"total_cost_usd": 0, "cost_source": "provider"}, None, False, "metered", 0),
    ({"total_cost_usd": 0.12, "cost_source": "provider", "usage_incomplete": True},
     None, False, "unknown", None),
    ({"total_cost_usd": 0.12, "cost_source": "budget"}, None, False, "unknown", None),
    ({"total_cost_usd": float("nan"), "cost_source": "provider"}, None, False, "unknown", None),
    ({"total_cost_usd": True, "cost_source": "provider"}, None, False, "unknown", None),
    ({}, None, False, "unknown", None),
    ({"total_cost_usd": 0}, "provider_temporarily_unavailable", False, "no_model", 0),
    ({"total_cost_usd": 0.02, "cost_source": "provider"}, "provider_temporarily_unavailable",
     False, "metered", 0.02),
    # Authoring spend on a provider-unavailable turn is never settled at 0.
    ({"total_cost_usd": 0, "author_cost_usd": 0.02}, "provider_temporarily_unavailable",
     False, "unknown", None),
    ({"total_cost_usd": 0, "author_cost_usd": 0.02, "cost_source": "provider"},
     "provider_temporarily_unavailable", False, "unknown", None),
    ({"total_cost_usd": 0, "author_spend_unknown": True}, "provider_temporarily_unavailable",
     False, "unknown", None),
    ({"total_cost_usd": 0, "reported_cost_usd": float("nan")},
     "provider_temporarily_unavailable", False, "unknown", None),
    ({"total_cost_usd": 0, "author_cost_usd": 0, "reported_cost_usd": 0.0,
      "author_spend_unknown": False}, "provider_temporarily_unavailable", False, "no_model", 0),
    ({}, None, True, "no_model", 0),
    # 12-16: a cap_hit before any provider request settled the whole hold.
    ({"input_tokens": 0, "output_tokens": 0, "cost_tokens": 0, "cost_source": "unknown",
      "usage_incomplete": True}, "cap_hit", False, "no_model", 0),
    ({"input_tokens": 900, "output_tokens": 0, "cost_source": "unknown",
      "usage_incomplete": True}, "cap_hit", False, "unknown", None),
])
def test_grant_turn_finish_settles_by_outcome(grant_ledger, start_grant, caplog,
                                              usage, error_code, no_model, outcome, cost):
    turn = start_grant()
    with caplog.at_level("ERROR", logger=paid.log.name):
        turn.finish(usage, error_code, no_model=no_model)
        turn.finish({"total_cost_usd": 9, "cost_source": "provider"})  # settles once
    settle = grant_ledger.grants.settle_grant_turn
    assert settle.call_count == 1
    assert settle.call_args.args[1] == turn.hold_id
    assert settle.call_args.kwargs["outcome"] == outcome
    assert settle.call_args.kwargs["cost_usd"] == cost  # never a default of 0 when missing
    assert turn.gateway_headers() == {}
    assert ("free_grant_usage_unknown" in caplog.text) == (outcome == "unknown")
    assert PLATFORM_KEY not in caplog.text


def test_grant_turn_finish_never_raises_and_alarms_a_replayed_overshoot(grant_ledger,
                                                                       start_grant, caplog):
    g = grant_ledger
    turn = start_grant()
    g.grants.settle_grant_turn.side_effect = RuntimeError("ledger down")
    turn.finish({"total_cost_usd": 0.1, "cost_source": "provider"})  # logged, left to the sweeper
    assert turn.gateway_headers() == {}
    g.grants.settle_grant_turn.side_effect = None
    g.grants.settle_grant_turn.return_value = SimpleNamespace(
        replayed=True, charged_usd=Decimal("0.5"))
    turn = start_grant()
    with caplog.at_level("ERROR", logger=paid.log.name):
        turn.finish({"total_cost_usd": 0.75, "cost_source": "provider"})
    assert "free_grant_settle_replayed" in caplog.text


def test_own_key_is_one_rule_an_unmounted_anthropic_key_spends_the_grant(grant_ledger,
                                                                         start_grant):
    """A stored Anthropic key is an own key only when a turn would mount it
    (plan studio_byok, status active). On plan none it is not: the turn
    reserves the grant and carries the platform key, and the author gate and
    ai_budget agree (the S3 critic finding)."""
    g = grant_ledger
    org = uuid.UUID(g.org)
    g.anthropic.get_key_status.return_value = {"configured": True}
    turn = start_grant()
    assert isinstance(turn, paid.GrantTurn)
    assert turn.gateway_headers() == {"X-Leaf-Gateway-Key": PLATFORM_KEY}
    g.grants.reserve_grant_turn.assert_called_once()
    assert paid._free_grant_org(object(), org) is True
    assert paid._own_key_connected(object(), org) is False
    # Active studio_byok plan: the Anthropic key is mounted, so it is an own key.
    g.stripe.account_summary.return_value.update(plan="studio_byok", status="active")
    assert paid._own_key_connected(object(), org) is True
    assert paid._free_grant_org(object(), org) is False
    g.stripe.account_summary.return_value["status"] = "past_due"
    assert paid._own_key_connected(object(), org) is False
    # Plan none with an OpenRouter key: unchanged, its own key, no grant.
    g.stripe.account_summary.return_value.update(plan="none", status="active")
    g.anthropic.get_key_status.return_value = {"configured": False}
    g.openrouter.get_key_status.return_value = {"configured": True}
    g.grants.reserve_grant_turn.reset_mock()
    assert start_grant() is None
    g.grants.reserve_grant_turn.assert_not_called()
    assert paid._own_key_connected(object(), org) is True
    # An unreadable Anthropic precedence on a mountable plan refuses uncharged.
    g.openrouter.get_key_status.return_value = {"configured": False}
    g.anthropic.get_key_status.side_effect = RuntimeError("vault down")
    g.stripe.account_summary.return_value["plan"] = "studio_byok"
    with pytest.raises(RuntimeError):
        paid._own_key_connected(object(), org)


def test_every_grant_turn_pins_its_route_no_cache(monkeypatch):
    """No route cache: two consecutive grant turns for the same org each PUT
    the gateway route, so a turn never runs on a route the owner switched."""
    import broker_client
    import requests

    puts = []

    def fake_put(url, *, json=None, headers=None, **_kw):  # noqa: A002 - requests' name
        puts.append((url, json, dict(headers or {})))
        return SimpleNamespace(status_code=200, json=lambda: {"choice": "gateway"})

    monkeypatch.setattr(requests, "put", fake_put)
    monkeypatch.setattr(broker_client, "harness_headers", lambda: {})

    def no_db():
        raise RuntimeError("no ledger in this test")  # finish logs; the sweeper owns it

    monkeypatch.setattr(paid.platform_link, "platform_db", no_db)
    org = uuid4()
    for _ in range(2):
        turn = paid.GrantTurn(org, uuid4(), Decimal("0.4"), PLATFORM_KEY,
                              "deepseek/deepseek-v4.1-flash")
        paid.ensure_grant_route("http://harness.invalid", org, turn)
        turn.finish({}, no_model=True)
    assert len(puts) == 2
    assert all(url == f"http://harness.invalid/model-route/{org}" for url, _, _ in puts)
    assert all(h["X-Leaf-Gateway-Key"] == PLATFORM_KEY for _, _, h in puts)
    # A finished turn has no key: the PUT is refused, never sent unkeyed.
    with pytest.raises(paid.GrantRefused) as refused:
        paid.ensure_grant_route("http://harness.invalid", org, turn)
    assert refused.value.status_code == 503
    assert len(puts) == 2


def test_free_grant_admission_loop_is_independent_of_the_trial_sweep(monkeypatch):
    """The waitlist admission loop starts whenever the grant is enabled, even
    with the guest trial sweep off (LEAF_TRIAL_SWEEP_INTERVAL_S=0), so the
    queue is always admitted; it never starts while the grant is disabled."""
    import threading

    import app as app_module

    for name, value in GRANT_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("LEAF_TRIAL_SWEEP_INTERVAL_S", "0")
    monkeypatch.delenv("LEAF_STUDIO_FREE_GRANT_ADMIT_INTERVAL_S", raising=False)
    monkeypatch.setattr(paid, "admit_waitlisted_tick", Mock(return_value=0))
    monkeypatch.setattr(app_module, "_trial_sweeper_stop", None)
    monkeypatch.setattr(app_module, "_free_grant_admit_stop", None)

    app_module.start_trial_sweeper()
    assert app_module._trial_sweeper_stop is None
    app_module.start_free_grant_admission()
    stop = app_module._free_grant_admit_stop
    try:
        assert stop is not None and not stop.is_set()
        assert any(t.name == "studio-free-grant-admission" and t.is_alive()
                   for t in threading.enumerate())
    finally:
        app_module.stop_free_grant_admission()
    assert stop.is_set() and app_module._free_grant_admit_stop is None

    for raw, expected in (("", 120), ("5", 30), ("600", 600), ("0", 0), ("x", 120),
                          ("-5", 120), ("999999", 120)):
        monkeypatch.setenv("LEAF_STUDIO_FREE_GRANT_ADMIT_INTERVAL_S", raw)
        assert app_module.free_grant_admit_interval_s() == expected

    # An explicit 0 turns off only this loop; a disabled grant never starts it.
    monkeypatch.setenv("LEAF_STUDIO_FREE_GRANT_ADMIT_INTERVAL_S", "0")
    app_module.start_free_grant_admission()
    assert app_module._free_grant_admit_stop is None
    monkeypatch.setenv("LEAF_STUDIO_FREE_GRANT_ADMIT_INTERVAL_S", "120")
    monkeypatch.delenv("LEAF_STUDIO_FREE_GRANT_ENABLED")
    app_module.start_free_grant_admission()
    assert app_module._free_grant_admit_stop is None


@pytest.fixture
def trial_mail(grant_ledger, monkeypatch):
    import studio_trial_email as mail

    monkeypatch.setenv("LEAF_STUDIO_RESEND_SECRET_ID", "test/resend")
    monkeypatch.setenv("LEAF_STUDIO_TRIAL_EMAIL_FROM", "Leaf Automation <hello@leafautomation.ai>")
    monkeypatch.setenv("LEAF_STUDIO_TRIAL_EMAIL_LINK", "https://example.org/?a=1&b=2")
    monkeypatch.setattr(mail, "_cached", ("", "", 0.0))
    post = Mock(return_value=nullcontext(SimpleNamespace(status_code=202)))
    monkeypatch.setattr(mail.requests, "post", post)
    grants = grant_ledger.grants
    grants.email_settings.return_value = {"admission_emails_paused": False}
    grants.pending_admission_emails.return_value = [{"org_id": grant_ledger.org}]
    grants.claim_admission_email.return_value = {"email": "recipient@example.org",
                                                "email_generation": 0,
                                                "email_attempted_at": RESET}
    return mail, post, grants


def test_trial_mail_paused_or_missing_config_never_loads_key(trial_mail, grant_ledger, monkeypatch):
    mail, post, grants = trial_mail
    grants.email_settings.return_value = {"admission_emails_paused": True}
    mail.send_pending()
    grants.email_settings.return_value = {"admission_emails_paused": False}
    for name in ("RESEND_SECRET_ID", "TRIAL_EMAIL_FROM", "TRIAL_EMAIL_LINK"):
        with monkeypatch.context() as patch:
            patch.delenv("LEAF_STUDIO_" + name)
            mail.send_pending()
    grant_ledger.stripe.load_secret.assert_not_called()
    grants.pending_admission_emails.assert_not_called()
    post.assert_not_called()


def test_trial_mail_sends_once_and_marks_only_success(trial_mail, grant_ledger, caplog):
    mail, post, grants = trial_mail
    grants.claim_admission_email.side_effect = [grants.claim_admission_email.return_value, None]
    mail.send_pending()
    mail.send_pending()
    post.assert_called_once()
    kwargs = post.call_args.kwargs
    assert kwargs["headers"]["Authorization"] == f"Bearer {PLATFORM_KEY}"
    assert kwargs["json"]["to"] == ["recipient@example.org"]
    assert "$1.00" in kwargs["json"]["text"] and "&amp;" in kwargs["json"]["html"]
    grants.mark_emailed.assert_called_once_with(grants.claim_admission_email.call_args.args[0],
                                                grant_ledger.org, generation=0, attempted_at=RESET)
    grant_ledger.stripe.load_secret.assert_called_once_with("test/resend")
    assert PLATFORM_KEY not in caplog.text and "recipient@example.org" not in caplog.text


@pytest.mark.parametrize("subject", ["guest-0123456789abcdef", "leaf-investor-demo|staging"])
def test_trial_email_never_queries_userinfo_for_guest_or_demo(grant_ledger, monkeypatch, subject):
    import investor_demo
    import requests

    get = Mock()
    monkeypatch.setattr(requests, "get", get)
    scope = {"headers": [(b"authorization", b"Bearer test")],
             "state": {"_integration_verified_expiry": paid.deps._VerifiedPlatformExpiry(
                 subject, float("inf"))}}
    token = investor_demo._SCOPE.set(scope)
    try:
        paid._capture_waitlist_email(object(), grant_ledger.org, subject)
    finally:
        investor_demo._SCOPE.reset(token)
    get.assert_not_called()
    grant_ledger.grants.needs_waitlist_email.assert_not_called()


def test_trial_mail_skips_missing_address(trial_mail):
    mail, post, grants = trial_mail
    grants.claim_admission_email.return_value["email"] = None
    mail.send_pending()
    post.assert_not_called()
    grants.mark_emailed.assert_not_called()
    grants.record_admission_email_failure.assert_not_called()


@pytest.mark.parametrize("failure", ["http", "transport"])
def test_trial_mail_failure_keeps_only_status(trial_mail, failure, caplog):
    mail, post, grants = trial_mail
    sensitive = f"{PLATFORM_KEY} recipient@example.org response-body"
    if failure == "http":
        post.return_value = nullcontext(SimpleNamespace(status_code=429, text=sensitive))
    else:
        post.side_effect = mail.requests.RequestException(sensitive)
    mail.send_pending()
    post.assert_called_once()
    grants.mark_emailed.assert_not_called()
    grants.record_admission_email_failure.assert_called_once()
    assert grants.record_admission_email_failure.call_args.kwargs == {
        "generation": 0, "attempted_at": RESET,
        "http_status": 429 if failure == "http" else None}
    assert all(token not in caplog.text for token in sensitive.split())


@pytest.fixture
def trial_admin_app():
    from fastapi import FastAPI
    from routers import studio_trial_admin

    app = FastAPI()
    app.include_router(studio_trial_admin.router)
    return app


@pytest.mark.parametrize("resource", ["summary", "waitlist", "daily", "notices"])
def test_trial_admin_reads_require_ops_secret(trial_admin_app, monkeypatch, resource):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_OPS_SECRET", "test-ops")
    path = "/api/admin/studio-trial/" + resource
    with TestClient(trial_admin_app) as client:
        assert client.get(path).status_code == 403
        assert client.get(path, headers={"X-Ops-Secret": "wrong"}).status_code == 403
        monkeypatch.delenv("LEAF_OPS_SECRET")
        assert client.get(path).status_code == 503


def test_trial_admin_ops_secret_cannot_write(trial_admin_app, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("LEAF_AUTH_LIVE", "0")
    monkeypatch.setenv("LEAF_OPS_SECRET", "test-ops")
    with TestClient(trial_admin_app, headers={"X-Ops-Secret": "test-ops"}) as client:
        for response in (
            client.post("/api/admin/studio-trial/admission-emails", json={"paused": False}),
            client.post(f"/api/admin/studio-trial/waitlist/{uuid4()}/resend-email"),
        ):
            assert response.status_code == 404
            assert response.json()["detail"] == "operator_not_found"


def test_trial_admin_resend_requires_admitted_org(trial_admin_app, grant_ledger):
    from fastapi.testclient import TestClient
    import operator_deps

    trial_admin_app.dependency_overrides[operator_deps.require_operator] = lambda: object()
    grant_ledger.grants.resend_admission_email.side_effect = [None, True, False]
    path = f"/api/admin/studio-trial/waitlist/{grant_ledger.org}/resend-email"
    with TestClient(trial_admin_app) as client:
        assert client.post(path).status_code == 404
        assert client.post(path).json()["queued"] is True
        assert client.post(path).json()["queued"] is False


def test_trial_admin_resend_daily_attempt_limit(trial_admin_app, grant_ledger):
    from fastapi.testclient import TestClient
    import operator_deps

    trial_admin_app.dependency_overrides[operator_deps.require_operator] = lambda: object()
    grant_ledger.grants.resend_admission_email.return_value = RESET
    with TestClient(trial_admin_app) as client:
        response = client.post(f"/api/admin/studio-trial/waitlist/{grant_ledger.org}/resend-email")
    assert response.status_code == 409
    assert response.json()["error"]["message"] == (
        "Today's delivery attempts for this account are used up. Try again after the daily reset."
    )
    assert response.json()["resets_at"] == "2026-12-15T00:00:00Z"


def test_trial_mail_retry_reuses_key_and_resend_changes_it(trial_mail, grant_ledger):
    mail, post, grants = trial_mail
    post.side_effect = [nullcontext(SimpleNamespace(status_code=status)) for status in (429, 202, 202)]
    mail.send_pending()
    mail.send_pending()
    grants.claim_admission_email.return_value["email_generation"] = 1
    mail.send_pending()
    keys = [call.kwargs["headers"]["Idempotency-Key"] for call in post.call_args_list]
    assert keys == [f"trial-ready:{grant_ledger.org}:{generation}" for generation in (0, 0, 1)]
    assert grants.mark_emailed.call_args.kwargs == {"generation": 1, "attempted_at": RESET}


def test_trial_admin_non_ascii_waitlist_cursor_returns_422(trial_admin_app, monkeypatch):
    from fastapi.testclient import TestClient
    import platform_link

    platform_link._ensure_platform_package()
    monkeypatch.setattr(platform_link, "platform_db", lambda: SimpleNamespace(connection=nullcontext))
    monkeypatch.setenv("LEAF_OPS_SECRET", "test-ops")
    with TestClient(trial_admin_app, headers={"X-Ops-Secret": "test-ops"}) as client:
        response = client.get("/api/admin/studio-trial/waitlist", params={"cursor": "_w=="})
    assert response.status_code == 422
    assert "Invalid waitlist cursor" in response.text


# --------------------------------------------------------------------------- #
# Free grant skip diagnostics: one INFO line per unused grant, no subject
# --------------------------------------------------------------------------- #
def _grant_skips(caplog):
    lines = [json.loads(r.getMessage()) for r in caplog.records
             if r.name == paid.log.name and "free_grant_skipped" in r.getMessage()]
    assert all(r.levelname == "INFO" for r in caplog.records
               if "free_grant_skipped" in r.getMessage())
    return lines


@pytest.mark.parametrize("reason", [
    "credential_grant", "auth_off", "demo_session", "trial_guest", "non_uuid_tenant",
    "session_org_mismatch", "not_bound_member", "own_openrouter_key",
])
def test_free_grant_skip_names_its_reason_once_without_the_subject(grant_ledger, start_grant,
                                                                   caplog, monkeypatch, reason):
    g = grant_ledger
    tenant, subject, session, grant = g.org, SUBJECT, {}, None
    if reason == "credential_grant":
        grant = object()
    elif reason == "auth_off":
        monkeypatch.setattr(paid.deps, "auth_live", lambda: False)
    elif reason == "demo_session":
        tenant = SimpleNamespace(verified_demo=True)
    elif reason == "trial_guest":
        tenant = SimpleNamespace(verified_trial=True)
    elif reason == "non_uuid_tenant":
        tenant = "demo-namespace"
    elif reason == "session_org_mismatch":
        session = {"org_id": str(uuid4())}
    elif reason == "not_bound_member":
        subject = "guest-0123456789abcdef"
    else:
        g.openrouter.get_key_status.return_value = {"configured": True}
    with caplog.at_level("INFO", logger=paid.log.name):
        assert paid.reserve_turn(tenant, subject, session, "turn-1", Decimal("2"), grant) is None
    skips = _grant_skips(caplog)
    assert [s["reason"] for s in skips] == [reason]
    assert set(skips[0]) == {"event", "org", "reason"}
    if reason in ("credential_grant", "auth_off", "session_org_mismatch",
                  "not_bound_member", "own_openrouter_key"):
        assert skips[0]["org"] == g.org
    if reason == "non_uuid_tenant":
        assert skips[0]["org"] == "demo-namespace"
    assert SUBJECT not in caplog.text and "guest-0123456789abcdef" not in caplog.text
    g.grants.reserve_grant_turn.assert_not_called()


def test_granted_or_disabled_grant_turn_logs_no_skip(grant_ledger, start_grant, caplog,
                                                     monkeypatch):
    with caplog.at_level("INFO", logger=paid.log.name):
        assert isinstance(start_grant(), paid.GrantTurn)
        monkeypatch.delenv("LEAF_STUDIO_FREE_GRANT_ENABLED")
        assert start_grant() is None
        assert start_grant(grant=object()) is None
        assert paid.reserve_turn("demo-namespace", SUBJECT, {}, "t", Decimal("2"), None) is None
    assert _grant_skips(caplog) == []


# --------------------------------------------------------------------------- #
# LocalLink: start_turn decides local/hosted once and sends it with the turn
# --------------------------------------------------------------------------- #
import turn_runner  # noqa: E402  (before any test swaps leaf_platform out)

LOCAL_DEVICE = str(uuid.UUID(int=7))
LOCAL_ROUTE_BODY = {"choice": "local_device",
                    "local_device": {"device_id": LOCAL_DEVICE, "model": "qwen3:8b"}}


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body

    def close(self):
        pass


def _local_start(ledger, monkeypatch, route):
    """start_turn for the ledger org with every collaborator faked; `route` is
    the harness's model-route answer body."""
    org, credits, stripe = ledger
    credits.local_turn_outcome.side_effect = (
        lambda code: "completed" if code is None else None if code == "local_turn_busy" else "failed")
    rec = {"get": [], "post": [], "relay": {}}

    def fake_get(url, headers=None, **_kw):
        rec["get"].append((url, dict(headers or {})))
        return _Resp(200, route)

    def fake_post(url, *, data=None, headers=None, **_kw):
        rec["post"].append((url, data, dict(headers or {})))
        return _Resp(200, {})

    tr = turn_runner
    for target, name, value in [
        (tr.context_packet, "build_packet", lambda *_a, **_kw: {}),
        (tr.broker_client, "harness_headers", lambda: {}),
        (tr.broker_client, "openrouter_gateway_headers", lambda _org: {}),
        (tr, "_harness_url", lambda: "http://harness.invalid"),
        (tr, "_prior_messages", lambda *_a, **_kw: []),
        (tr.session_store, "try_begin_turn", lambda *_a, **_kw: True),
        (tr.session_store, "append_event", lambda *_a, **_kw: 1),
        (tr.session_store, "end_turn", lambda *_a, **_kw: None),
        (tr.session_store, "get_session", lambda sid: {
            "session_id": sid, "tenant_id": org, "org_id": org, "drawing_id": "dwg-1", "model": None}),
        (tr, "_auto_confirm_reads", lambda *_a, **_kw: None),
        (tr, "_kick_queued", lambda *_a, **_kw: None),
        (tr.session_policy, "get_policy", lambda *_a, **_kw: "confirm_all"),
        (tr.entitlements, "entitlements_for", lambda *_a, **_kw: {"converse": True}),
        (tr.requests, "get", fake_get),
        (tr.requests, "post", fake_post),
        (tr, "_spawn_relay", lambda *_a, **kwargs: rec["relay"].update(kwargs)),
    ]:
        monkeypatch.setattr(target, name, value)

    def start():
        tr.start_turn(org, "s-local", text="hi", subject=SUBJECT, turn_id="turn-1",
                      entitlement_tier="hosted_pro", entitlement_roles=(),
                      entitlement_elevated=False)
        url, data, headers = rec["post"][-1]
        return data, json.loads(data.decode("utf-8")), headers

    rec["start"] = start
    return rec


def test_local_route_dispatches_local_with_zero_credit_and_no_hold(ledger, monkeypatch):
    org, credits, stripe = ledger
    stripe.sync_usage_grant.return_value = SimpleNamespace(allowed=False, headroom_usd=Decimal("0"))
    credits.reserve.return_value = _refusal(credits, "insufficient_credit")
    rec = _local_start(ledger, monkeypatch, LOCAL_ROUTE_BODY)
    _raw, body, _headers = rec["start"]()
    assert body["route_kind"] == "local_device"
    url, headers = rec["get"][0]
    assert len(rec["get"]) == 1 and url == f"http://harness.invalid/model-route/{org}"
    assert headers["x-leaf-subject"] == SUBJECT
    credits.reserve.assert_not_called()
    stripe.account_summary.assert_not_called()
    stripe.sync_usage_grant.assert_not_called()


def test_local_terminal_writes_one_zero_usage_row_and_none_on_repeat(ledger, monkeypatch):
    org, credits, stripe = ledger
    rec = _local_start(ledger, monkeypatch, LOCAL_ROUTE_BODY)
    rec["start"]()
    on_terminal = rec["relay"]["on_terminal"]
    assert getattr(on_terminal, "accepts_error_code", False) is True
    on_terminal("turn-1", {"input_tokens": 12, "output_tokens": 7}, "end_turn", None)
    on_terminal("turn-1", {"input_tokens": 12, "output_tokens": 7}, "end_turn", None)
    assert credits.record_local_usage.call_count == 1
    kw = credits.record_local_usage.call_args.kwargs
    assert kw["turn_ref"] == f"local:{org}:turn-1" and kw["outcome"] == "completed"
    assert (kw["device_id"], kw["model"]) == (LOCAL_DEVICE, "qwen3:8b")
    assert (kw["prompt_tokens"], kw["completion_tokens"]) == (12, 7)
    credits.reserve.assert_not_called()
    credits.settle.assert_not_called()
    # A busy device never started the turn: no usage row at all.
    credits.record_local_usage.reset_mock()
    rec["start"]()
    rec["relay"]["on_terminal"]("turn-1", {}, "error", "local_turn_busy")
    credits.record_local_usage.assert_not_called()


def _route_unreachable(*_a, **_kw):
    raise OSError("route unreadable")


@pytest.mark.parametrize("fake_get", [
    _route_unreachable,
    lambda *_a, **_kw: _Resp(503, {"choice": "local_device"}),
    lambda *_a, **_kw: _Resp(200, {"choice": "local_device", "local_device": {"model": "x"}}),
])
def test_local_route_read_failure_reserves_normally_as_hosted(ledger, monkeypatch, fake_get):
    org, credits, stripe = ledger
    rec = _local_start(ledger, monkeypatch, LOCAL_ROUTE_BODY)
    monkeypatch.setattr(turn_runner.requests, "get", fake_get)
    _raw, body, _headers = rec["start"]()
    assert body["route_kind"] == "hosted"
    assert credits.reserve.call_count == 1
    assert credits.reserve.call_args.kwargs["turn_ref"] == f"studio:{org}:turn-1"
    assert body["budget_usd"] == 0.2  # the hold is the harness ceiling, as before
    credits.record_local_usage.assert_not_called()


def test_local_hosted_route_is_the_old_dispatch_plus_route_kind(ledger, monkeypatch):
    org, credits, stripe = ledger
    rec = _local_start(ledger, monkeypatch, {"choice": "gateway"})
    new_raw, new_body, new_headers = rec["start"]()
    new_reserve = credits.reserve.call_args
    monkeypatch.setattr(paid.TurnRoute, "dispatch_fields", lambda _self: {})
    old_raw, old_body, old_headers = rec["start"]()
    assert "route_kind" not in old_body
    assert new_raw == old_raw[:-1] + b',"route_kind":"hosted"}'
    assert list(new_body.items()) == list(old_body.items()) + [("route_kind", "hosted")]
    assert new_headers == old_headers
    assert credits.reserve.call_args == new_reserve and credits.reserve.call_count == 2
    credits.record_local_usage.assert_not_called()


@pytest.mark.parametrize("route, kind", [(LOCAL_ROUTE_BODY, "local_device"), ({"choice": "gateway"}, "hosted")])
def test_local_turn_payload_carries_no_budget_and_the_subject_the_harness_checks(
        ledger, monkeypatch, route, kind):
    """A local turn has no hold, so no budget ceiling rides it; every non-guest turn
    carries the subject the harness's route check is keyed on (S5d)."""
    org, credits, stripe = ledger
    rec = _local_start(ledger, monkeypatch, route)
    turn_runner.start_turn(org, "s-local", text="hi", subject=SUBJECT, turn_id="turn-1",
                           budget_usd=0.5, entitlement_tier="hosted_pro", entitlement_roles=(),
                           entitlement_elevated=False)
    _url, data, headers = rec["post"][-1]
    body = json.loads(data.decode("utf-8"))
    assert body["route_kind"] == kind
    if kind == "local_device":
        assert "budget_usd" not in body and headers["x-leaf-subject"] == SUBJECT
        credits.reserve.assert_not_called()
    else:
        assert body["budget_usd"] == 0.2 and headers["x-leaf-subject"] == SUBJECT
        assert credits.reserve.call_count == 1


# --------------------------------------------------------------------------- #
# S5d (money path): subject on every non-guest turn; no unheld hosted author
# --------------------------------------------------------------------------- #
from routers import author as author_router  # noqa: E402  (before any test swaps leaf_platform out)

GUEST_SUBJECT = "guest-0123456789abcdef"


@pytest.mark.parametrize("route", [LOCAL_ROUTE_BODY, {"choice": "gateway"}])
def test_s5d_every_non_guest_dispatch_carries_the_verified_subject_guest_none(
        ledger, monkeypatch, route):
    org, credits, stripe = ledger
    rec = _local_start(ledger, monkeypatch, route)
    _raw, _body, headers = rec["start"]()
    assert headers["x-leaf-subject"] == SUBJECT
    turn_runner.start_turn(org, "s-local", text="hi", subject=GUEST_SUBJECT, turn_id="turn-2",
                           entitlement_tier="hosted_pro", entitlement_roles=(),
                           entitlement_elevated=False)
    _url, data, guest_headers = rec["post"][-1]
    assert json.loads(data.decode("utf-8"))["route_kind"] == "hosted"
    assert "x-leaf-subject" not in guest_headers


@pytest.mark.parametrize("reason, outcome", [
    ("end_turn", "completed"), ("interrupted", "failed"), ("cancelled", "failed"),
    ("error", "failed"), ("timeout", "failed")])
def test_s5d_local_finish_outcome_follows_the_stop_reason(ledger, monkeypatch, reason, outcome):
    org, credits, stripe = ledger
    rec = _local_start(ledger, monkeypatch, LOCAL_ROUTE_BODY)
    rec["start"]()
    rec["relay"]["on_terminal"]("turn-1", {}, reason, None)
    assert credits.record_local_usage.call_args.kwargs["outcome"] == outcome


def _author_call(monkeypatch, tenant, *, budget=None, recorded=None):
    staged = []
    for target, name, value in [
        (author_router.deps, "auth_live", lambda: True),
        (author_router, "customization_enabled", lambda *_a: True),
        (author_router.agent_gate, "author_plan_mode", lambda *_a: False),
        (author_router.turn_runner, "turn_plan_choice", lambda *_a: None),
        (author_router.turn_runner, "turn_budget", lambda *_a: recorded),
        (author_router.deps, "stage_author_identity", lambda t, *_a: t),
        (author_router, "_customization_gate", lambda *_a: None),
        (author_router, "_free_grant_author_gate", lambda _t, _s, _tt, b: b),
        (author_router.CustomizationService, "configured", classmethod(lambda cls: SimpleNamespace(
            enqueue_stage=lambda **kw: staged.append(kw) or {"status": "staged"},
            stage=lambda **kw: staged.append(kw) or {"status": "staged"}))),
    ]:
        monkeypatch.setattr(target, name, value)
    req = author_router.AuthorRequest.model_validate(
        {"description": "draw a box", **({"budget_usd": budget} if budget else {})})
    result = author_router.author(req, tenant=tenant, idempotency_key="author:k",
                                  authority_session_id="s-local", authority_turn_id="turn-1",
                                  author_async=None, author_poll_change_set=None)
    return result, staged


def test_s5d_author_refuses_a_build_bound_to_a_local_turn(ledger, monkeypatch):
    org, credits, stripe = ledger
    monkeypatch.setattr(turn_runner, "_active_local_turns", set())
    rec = _local_start(ledger, monkeypatch, LOCAL_ROUTE_BODY)
    rec["start"]()  # the real dispatch marks this turn local
    # Even a recorded or requested budget never lets a local turn reach the hosted author.
    result, staged = _author_call(monkeypatch, org, budget=0.2, recorded=Decimal("0.5"))
    assert result.status_code == 409 and staged == []
    body = json.loads(result.body)
    assert body["error_code"] == "local_turn_no_hosted_build" and body["harness_not_called"] is True
    assert "credit model" in body["error"]["message"]
    turn_runner._drop_turn_grant(org, "s-local", "turn-1")  # the terminal clears the marker
    result, staged = _author_call(monkeypatch, org, budget=0.2)
    assert result == {"status": "staged"} and len(staged) == 1


def test_s5d_author_refuses_an_unbudgeted_turn_build_for_a_usage_org(ledger, monkeypatch):
    org, credits, stripe = ledger
    monkeypatch.setattr(turn_runner, "_active_local_turns", set())
    result, staged = _author_call(monkeypatch, org)
    assert result.status_code == 402 and staged == []
    assert json.loads(result.body)["error_code"] == "author_budget_required"
    # A budgeted call, or an org that is not on Leaf-paid usage, builds as before.
    result, staged = _author_call(monkeypatch, org, budget=0.2)
    assert result == {"status": "staged"} and staged[0]["budget_usd"] == Decimal("0.2")
    stripe.account_summary.return_value["plan"] = "none"
    result, staged = _author_call(monkeypatch, org)
    assert result == {"status": "staged"} and "budget_usd" not in staged[0]
    # An unreadable plan refuses (fail closed for money).
    stripe.account_summary.side_effect = RuntimeError("db down")
    result, staged = _author_call(monkeypatch, org)
    assert result.status_code == 402 and staged == []


# --------------------------------------------------------------------------- #
# S5e (money path): harness no-model refusals settle a grant hold at $0
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("code", sorted(paid.NO_MODEL_REFUSAL_CODES))
def test_s5e_no_model_refusal_settles_the_grant_hold_at_zero_only_without_usage(
        grant_ledger, start_grant, caplog, code):
    """A turn the harness refused before any model call (it streams only an error
    event, so its usage is empty) settles at $0; any reported token or spend keeps
    the conservative full-hold path."""
    assert {"route_mismatch", "local_turn_busy", "local_device_forbidden",
            "local_turn_no_hosted_build"} == set(paid.NO_MODEL_REFUSAL_CODES)
    # The harness's refusal event reaches the settler as this error code.
    assert turn_runner._terminal_error_code(
        {"error": {"error_code": code, "message": "x"}, "stop_reason": "error"}) == code
    settle = grant_ledger.grants.settle_grant_turn
    for usage, outcome, cost in [
        ({}, "no_model", 0),
        ({"input_tokens": 0, "output_tokens": 0, "cost_tokens": 0, "total_cost_usd": 0}, "no_model", 0),
        ({"input_tokens": 40, "output_tokens": 0}, "unknown", None),
        ({"cost_tokens": 3}, "unknown", None),
        ({"input_tokens": 0, "output_tokens": 0, "author_cost_usd": 0.02}, "unknown", None),
        ({"total_cost_usd": 0, "reported_cost_usd": 0.01}, "unknown", None),
        ({"author_spend_unknown": True}, "unknown", None),
        ({"usage_incomplete": True}, "unknown", None),
    ]:
        settle.reset_mock()
        caplog.clear()
        with caplog.at_level("ERROR", logger=paid.log.name):
            start_grant().finish(usage, code)
        assert settle.call_count == 1
        assert (settle.call_args.kwargs["outcome"], settle.call_args.kwargs["cost_usd"]) == (
            outcome, cost), usage
        assert ("free_grant_usage_unknown" in caplog.text) == (outcome == "unknown")
    # Any other terminal code with empty usage is still unknown (the full hold).
    settle.reset_mock()
    start_grant().finish({}, "turn_rejected")
    assert settle.call_args.kwargs["outcome"] == "unknown"


def test_s5e_author_stage_refuses_a_build_bound_to_a_local_turn(ledger, monkeypatch):
    org, credits, stripe = ledger
    monkeypatch.setattr(turn_runner, "_active_local_turns", set())
    rec = _local_start(ledger, monkeypatch, LOCAL_ROUTE_BODY)
    rec["start"]()  # the real dispatch marks this turn local
    staged = []
    for target, name, value in [
        (author_router.deps, "auth_live", lambda: True),
        (author_router.agent_gate, "author_plan_mode", lambda *_a: False),
        (author_router.turn_runner, "turn_plan_choice", lambda *_a: None),
        (author_router.turn_runner, "turn_budget", lambda *_a: Decimal("0.5")),
        (author_router.deps, "stage_author_identity", lambda t, *_a: t),
        (author_router, "_customization_gate", lambda *_a: None),
        (author_router, "_free_grant_author_gate", lambda _t, _s, _tt, b: b),
        (author_router.CustomizationService, "configured", classmethod(lambda cls: SimpleNamespace(
            enqueue_stage=lambda **kw: staged.append(kw) or {"status": "staged"},
            stage=lambda **kw: staged.append(kw) or {"status": "staged"}))),
    ]:
        monkeypatch.setattr(target, name, value)

    def stage_call():
        req = author_router.StageRequest.model_validate(
            {"description": "draw a box", "mode": "build", "idempotency_key": "stage:k",
             "budget_usd": 0.2})
        return author_router.stage(req, tenant=org, authority_session_id="s-local",
                                   authority_turn_id="turn-1")

    result = stage_call()
    assert result.status_code == 409 and staged == []
    body = json.loads(result.body)
    assert body["error_code"] == "local_turn_no_hosted_build" and body["harness_not_called"] is True
    turn_runner._drop_turn_grant(org, "s-local", "turn-1")  # the terminal clears the marker
    assert stage_call() == {"status": "staged"} and len(staged) == 1


# --------------------------------------------------------------------------- #
# R1 (money path): truthful turn_usage receipt (model, payer, charge_usd)
# --------------------------------------------------------------------------- #
def test_r1_turn_usage_receipt_stamps_all_payers_and_strips_spoofed_fields(grant_ledger, start_grant):
    org = uuid.UUID(grant_ledger.org)
    grant_turn = start_grant()
    paid_turn = paid.PaidTurn(org, uuid4(), Decimal("0.5"))
    local_turn = paid.LocalTurn(
        str(org), f"local:{org}:t-loc",
        paid.TurnRoute("local_device", LOCAL_DEVICE, "qwen3:8b"), Decimal("1"),
    )

    # 1. Lite free credit (metered + $0 provider refusal + incomplete/unknown/MAX_USD fail closed)
    free_ok = paid.stamp_turn_usage(
        {"provider": "gateway", "gateway_preset": "openrouter",
         "model": "deepseek/deepseek-v4.1-flash", "total_cost_usd": 0.0012341,
         "cost_source": "provider", "usage_incomplete": False,
         "payer": "byok_openrouter", "charge_usd": 0},
        paid=grant_turn,
    )
    assert free_ok["model"] == "deepseek/deepseek-v4.1-flash"
    assert free_ok["payer"] == "free_credit"
    assert free_ok["charge_usd"] == 0.001235  # ROUND_CEILING to microdollars

    free_zero = paid.stamp_turn_usage(
        {"provider": "gateway", "gateway_preset": "openrouter",
         "model": "deepseek/deepseek-v4.1-flash", "total_cost_usd": 0,
         "cost_source": "provider", "usage_incomplete": False},
        paid=grant_turn,
    )
    assert free_zero["payer"] == "free_credit" and free_zero["charge_usd"] == 0.0

    for bad_free in [
        {"provider": "gateway", "model": "deepseek/deepseek-v4.1-flash",
         "usage_incomplete": True, "cost_source": "unknown", "charge_usd": 0.0},
        # Defect #7: author_spend_unknown must fail closed even when total_cost_usd > 0
        {"provider": "gateway", "model": "deepseek/deepseek-v4.1-flash",
         "total_cost_usd": 0.001, "cost_source": "provider", "author_spend_unknown": True},
        # Defect #7: exceed studio_credits.MAX_USD (999999.999999)
        {"provider": "gateway", "model": "deepseek/deepseek-v4.1-flash",
         "total_cost_usd": 1_000_000.0, "cost_source": "provider"},
        {"provider": "gateway", "model": "deepseek/deepseek-v4.1-flash",
         "total_cost_usd": 999_999.9999991, "cost_source": "provider"},
    ]:
        out = paid.stamp_turn_usage(bad_free, paid=grant_turn)
        assert out["payer"] == "free_credit" and "charge_usd" not in out, bad_free
    assert paid.grant_outcome(
        {"total_cost_usd": 0.001, "cost_source": "provider", "author_spend_unknown": True}
    ) == ("unknown", None)

    # 2. OpenRouter BYOK (Defect #1, #5, #6: strict key format, provider=="gateway", strict cost verification)
    assert paid.has_usable_gateway_key({paid.GATEWAY_KEY_HEADER: "sk-or-v1-user"}) is True
    for bad_hdr in [
        {},
        {paid.GATEWAY_KEY_HEADER: paid.UNAVAILABLE_GATEWAY_KEY},
        {paid.GATEWAY_KEY_HEADER: "SK-OR-UNAVAILABLE"},
        {paid.GATEWAY_KEY_HEADER: "  sk-or-unavailable  "},
        {paid.GATEWAY_KEY_HEADER: "not-a-key"},
        {paid.GATEWAY_KEY_HEADER: "sk-or-"},
        {paid.GATEWAY_KEY_HEADER: "sk-or-" + "a" * 600},
        {paid.GATEWAY_KEY_HEADER: "sk-or-abc\nxyz"},
        {paid.GATEWAY_KEY_HEADER: "sk-or-abc xyz"},
    ]:
        assert paid.has_usable_gateway_key(bad_hdr) is False, bad_hdr
    byok = paid.stamp_turn_usage(
        {"provider": "gateway", "gateway_preset": "openrouter",
         "model": "anthropic/claude-sonnet-4.6", "total_cost_usd": 0.0152,
         "cost_source": "provider", "usage_incomplete": False, "payer": "free_credit"},
        paid=None, byok_openrouter=True,
    )
    assert (byok["model"], byok["payer"], byok["charge_usd"]) == (
        "anthropic/claude-sonnet-4.6", "byok_openrouter", 0.0152)
    # Defect #5: provider=None must NOT be misclassified as byok_openrouter
    byok_no_prov = paid.stamp_turn_usage(
        {"total_cost_usd": 0.01, "cost_source": "provider"},
        paid=None, byok_openrouter=True,
    )
    assert "payer" not in byok_no_prov and "charge_usd" not in byok_no_prov
    # Defect #1: byok_openrouter never fabricates $0.00 or accepts unknown/unverified spend
    for bad_byok in [
        {"provider": "gateway", "total_cost_usd": 0, "cost_source": "unknown"},
        {"provider": "gateway", "total_cost_usd": 0},
        {"provider": "gateway", "total_cost_usd": 0, "cost_source": "provider", "author_cost_usd": 0.05},
        {"provider": "gateway", "total_cost_usd": 0.01, "cost_source": "provider", "author_spend_unknown": True},
        {"provider": "gateway", "total_cost_usd": 1_000_000.0, "cost_source": "provider"},
        {"provider": "gateway", "total_cost_usd": 1e100, "cost_source": "provider"},
    ]:
        out = paid.stamp_turn_usage(bad_byok, paid=None, byok_openrouter=True)
        assert out["payer"] == "byok_openrouter" and "charge_usd" not in out, bad_byok

    # 3. Trial (Defect #2: settles total_cost_usd only, never prefers reported_cost_usd, preserves BYOK)
    trial_ok = paid.stamp_turn_usage(
        {"provider": "gateway", "model": "deepseek/deepseek-v4.1-flash",
         "reported_cost_usd": 0.0, "total_cost_usd": 0.25, "cost_source": "provider"},
        paid=None, dispatch_source="trial",
    )
    assert (trial_ok["payer"], trial_ok["charge_usd"]) == ("free_credit", 0.25)
    for bad_trial in [
        {"provider": "gateway", "total_cost_usd": 0, "cost_source": "unknown"},
        {"provider": "gateway", "total_cost_usd": 0},
        {"provider": "gateway", "total_cost_usd": 0, "cost_source": "provider", "author_cost_usd": 0.05},
        {"provider": "gateway", "total_cost_usd": 0.01, "cost_source": "provider", "author_spend_unknown": True},
    ]:
        out = paid.stamp_turn_usage(bad_trial, paid=None, dispatch_source="trial")
        assert out["payer"] == "free_credit" and "charge_usd" not in out, bad_trial
    trial_byok = paid.stamp_turn_usage(
        {"provider": "gateway", "total_cost_usd": 0.02, "cost_source": "provider"},
        paid=None, dispatch_source="trial", byok_openrouter=True,
    )
    assert (trial_byok["payer"], trial_byok["charge_usd"]) == ("byok_openrouter", 0.02)

    # 4. LocalLink device turn (always $0, even if untrusted usage claims spend)
    local = paid.stamp_turn_usage(
        {"provider": "openai_compatible", "models": ["qwen3:8b"],
         "total_cost_usd": 9.99, "payer": "paid_workspace", "charge_usd": 9.99},
        paid=local_turn,
    )
    assert (local["model"], local["payer"], local["charge_usd"]) == ("qwen3:8b", "local_device", 0.0)

    # 5. Paid workspace (Defect #3: measured reported_cost_usd ONLY, reconciled with PaidTurn.finish)
    ws = paid.stamp_turn_usage(
        {"provider": "anthropic", "models": ["claude-sonnet-4-5"],
         "reported_cost_usd": 0.0234569, "total_cost_usd": 0.19},
        paid=paid_turn,
    )
    assert (ws["model"], ws["payer"], ws["charge_usd"]) == (
        "claude-sonnet-4-5", "paid_workspace", 0.023456)
    for bad_ws in [
        {"provider": "anthropic", "models": ["claude-sonnet-4-5"], "total_cost_usd": 0.19},
        {"provider": "openai", "total_cost_usd": 0.1234561, "cost_source": "provider", "usage_incomplete": False},
        {"provider": "openai", "total_cost_usd": 0, "cost_source": "provider", "author_cost_usd": 0.05},
        {"provider": "openai", "total_cost_usd": 0, "cost_source": "provider", "author_spend_unknown": True},
        {"provider": "anthropic", "reported_cost_usd": 0.0, "author_cost_usd": 0.05},
        {"provider": "anthropic", "reported_cost_usd": 0.01, "author_spend_unknown": True},
        {"provider": "anthropic", "reported_cost_usd": 1_000_000.0},
        {"provider": "anthropic", "reported_cost_usd": 1e100},
    ]:
        out = paid.stamp_turn_usage(bad_ws, paid=paid_turn)
        assert out["payer"] == "paid_workspace" and "charge_usd" not in out, bad_ws
    # PaidTurn + byok_openrouter with reported_cost_usd > 0 stays reconciled with PaidTurn.finish
    ws_gw_measured = paid.stamp_turn_usage(
        {"provider": "gateway", "reported_cost_usd": 0.05, "total_cost_usd": 0.05, "cost_source": "provider"},
        paid=paid_turn, byok_openrouter=True,
    )
    assert (ws_gw_measured["payer"], ws_gw_measured["charge_usd"]) == ("paid_workspace", 0.05)


def test_r1_relay_streams_stamped_turn_usage_and_free_provider_error_charges_zero(
        grant_ledger, monkeypatch):
    """End-to-end turn_runner relay proof: SSE turn_usage carries model/payer/charge_usd,
    and a busy/unavailable free provider settles the grant hold at $0 without Claude fallback."""
    import threading

    org = grant_ledger.org
    done = threading.Event()
    appended = []

    class _StreamResp:
        status_code = 200

        def __init__(self, events):
            self._lines = [json.dumps(e) for e in events]

        def iter_lines(self, decode_unicode=True):
            yield from self._lines

        def close(self):
            pass

    monkeypatch.setattr(turn_runner.session_store, "append_event",
                        lambda _sid, _tid, et, data: appended.append((et, dict(data))))
    monkeypatch.setattr(turn_runner.session_store, "end_turn", lambda *_a: done.set())
    monkeypatch.setattr(turn_runner.agent_ledger, "append", lambda *_a: None)
    monkeypatch.setattr(turn_runner.telemetry_sink, "emit", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_runner, "_auto_confirm_reads", lambda *_a: None)
    monkeypatch.setattr(turn_runner, "_kick_queued", lambda *_a: None)
    monkeypatch.setattr(turn_runner.api_cost_meter, "cost_meter_enabled", lambda: False)

    grant_turn = paid.GrantTurn(
        uuid.UUID(org), uuid4(), Decimal("0.5"), PLATFORM_KEY, "deepseek/deepseek-v4.1-flash",
    )
    receipt = paid.turn_receipt(grant_turn)
    assert PLATFORM_KEY not in repr(receipt)

    def finish_grant(_tid, usage, reason, error_code=None):
        grant_turn.finish(usage, error_code or ("cap_hit" if reason == "cap_hit" else None))

    finish_grant.accepts_error_code = True  # type: ignore[attr-defined]
    resp = _StreamResp([
        {"type": "turn_usage", "data": {
            "provider": "gateway", "gateway_preset": "openrouter",
            "model": "deepseek/deepseek-v4.1-flash", "input_tokens": 0, "output_tokens": 0,
            "cost_tokens": 0, "total_cost_usd": 0, "usage_incomplete": False,
            "cost_source": "provider",
        }},
        {"type": "error", "data": {
            "error": {"error_code": "provider_temporarily_unavailable", "message": "busy", "retryable": True},
            "stop_reason": "error",
        }},
    ])
    turn_runner._spawn_relay(
        org, "s-r1", "t-r1", resp, 10.0,
        on_terminal=finish_grant, turn_receipt=receipt,
    )
    assert done.wait(timeout=5.0)
    usage_events = [data for et, data in appended if et == "turn_usage"]
    assert len(usage_events) == 1
    assert usage_events[0]["model"] == "deepseek/deepseek-v4.1-flash"
    assert usage_events[0]["payer"] == "free_credit"
    assert usage_events[0]["charge_usd"] == 0.0
    settle = grant_ledger.grants.settle_grant_turn
    assert settle.call_count == 1
    assert settle.call_args.kwargs["outcome"] == "no_model"
    assert settle.call_args.kwargs["cost_usd"] == 0

    # Defect #4: relay fails closed if stamp_usage raises — spoofed payer/charge_usd are stripped
    done.clear()
    appended.clear()

    class _ExplodingReceipt:
        def stamp_usage(self, _data):
            raise RuntimeError("boom")

    spoofed_resp = _StreamResp([
        {"type": "turn_usage", "data": {
            "provider": "gateway", "model": "deepseek/deepseek-v4.1-flash",
            "payer": "local_device", "charge_usd": 0.0,
        }},
        {"type": "turn_complete", "data": {"stop_reason": "end_turn"}},
    ])
    turn_runner._spawn_relay(
        org, "s-r1-fail", "t-r1-fail", spoofed_resp, 10.0,
        turn_receipt=_ExplodingReceipt(),
    )
    assert done.wait(timeout=5.0)
    ev = [data for et, data in appended if et == "turn_usage"][0]
    assert "payer" not in ev and "charge_usd" not in ev
