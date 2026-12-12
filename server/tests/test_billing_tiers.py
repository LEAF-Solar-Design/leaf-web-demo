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
from decimal import Decimal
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
