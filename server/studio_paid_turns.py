"""Reserve workspace credit at dispatch. Only SDK-reported cost is billable."""
import logging
import math
import uuid
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN

import deps
import platform_link

log = logging.getLogger(__name__)
MICRO = Decimal("0.000001")


class PaymentRequired(Exception):
    pass


def measured_cost(usage):
    # total_cost_usd may include budget estimates, even for successful runs.
    value = usage.get("reported_cost_usd")
    if type(value) not in (int, float) or value < 0 or not math.isfinite(value):
        return None
    return Decimal(str(value)).quantize(MICRO, rounding=ROUND_DOWN)


@dataclass(frozen=True)
class PaidTurn:
    org: uuid.UUID
    hold_id: uuid.UUID
    budget: Decimal

    def finish(self, usage):
        try:
            db = platform_link.platform_db()
            from leaf_platform import studio_credits, studio_stripe
            with db.connection() as conn:
                studio_credits.settle(conn, self.hold_id, usage_usd=measured_cost(usage))
                summary = studio_stripe.account_summary(conn, self.org)
                if Decimal(summary["unbilled_usd"]) >= studio_stripe.USAGE_THRESHOLD_USD:
                    studio_stripe.maybe_invoice_unbilled_usage(conn, self.org)
        except Exception as exc:
            # Never strand the session or replay a dispatch after a billing error.
            log.error("Studio settlement needs review for hold %s (%s)",
                      self.hold_id, type(exc).__name__)


def reserve_turn(tenant, subject, session, turn_id, budget, grant):
    if (grant is not None or not deps.auth_live() or getattr(tenant, "verified_demo", False)
            or getattr(tenant, "verified_trial", False)):
        return None
    try:
        org = uuid.UUID(str(tenant))
    except ValueError:
        return None  # Standalone demo namespaces have no platform billing account.
    db = platform_link.platform_db()
    from leaf_platform import studio_credits, studio_stripe
    with db.connection() as conn:
        account = studio_stripe.account_summary(conn, org)
        if account["plan"] == "none":
            return None
        bound_org, _ = deps.resolve_active_platform_tenant_authority(subject)
        if bound_org != str(org) or str(session.get("org_id") or org) != str(org):
            raise PaymentRequired("Reopen this project in its billing workspace.")
        if account["plan"] == "studio_byok":
            raise PaymentRequired("Check your Studio plan and connect your Anthropic key in Account.")
        gate = studio_stripe.sync_usage_grant(conn, org)
        if not gate.allowed or account["subscription_paid_count"] < 1:
            raise PaymentRequired("Check your subscription and monthly usage limit in Account.")
        cap = min(gate.headroom_usd, budget).quantize(MICRO, rounding=ROUND_DOWN)
        if cap <= 0:
            raise PaymentRequired("No Studio usage budget remains for this run.")
        hold = studio_credits.reserve(
            conn, studio_credits.Principal("org", str(org)),
            turn_ref=f"studio:{org}:{turn_id}", payer="leaf_usage",
            max_hold_usd=cap, min_usd=min(cap, studio_credits.DEFAULT_MIN_USD),
        )
        if isinstance(hold, studio_credits.Refusal):
            if hold.reason == "turn_in_progress":
                raise PaymentRequired("Wait for the current workspace run to finish and try again.")
            raise PaymentRequired("Check the remaining Studio usage budget in Account.")
        return PaidTurn(org, hold.hold_id, hold.amount_usd)
