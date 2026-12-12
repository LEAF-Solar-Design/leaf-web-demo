"""Studio dispatch boundary. No network or customer accounts."""
from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4
import sys

import pytest

import studio_paid_turns as paid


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
