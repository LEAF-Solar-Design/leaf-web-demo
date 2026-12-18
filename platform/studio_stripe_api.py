"""HTTP routes for Studio Stripe billing (new Studio P4-S5), mounted under /api.

* ``GET  /api/studio/billing/account``  caller org's plan, status and usage.
* ``GET  /api/studio/billing/quote``    estimated turn cost without a credit hold.
* ``POST /api/studio/billing/checkout`` owner-only; a Stripe Checkout URL.
* ``POST /api/studio/billing/portal``   owner-only; a Stripe Customer Portal URL
  for the org's stored customer (manage payment methods, cancel online).
* ``POST /api/studio/billing/webhook``  Stripe only. No Auth0: the request is
  authenticated by its ``Stripe-Signature`` over the exact raw bytes, checked
  before any database connection is taken. Bodies over 1 MiB are refused
  while streaming, so a large body never sits in memory.
"""
from __future__ import annotations

import os
import uuid
from decimal import Decimal
from typing import Any, Literal, Optional, Tuple

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr
from starlette.concurrency import run_in_threadpool

from . import db, studio_legal, studio_stripe
from . import deps as platform_deps
from .deps import get_org_id, require_auth_when_live

router = APIRouter(prefix="/studio/billing", tags=["studio-billing"])


class StudioCheckoutBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan: Literal["studio_byok", "studio_usage"]
    success_url: str = Field(min_length=1, max_length=studio_stripe.MAX_URL)
    cancel_url: str = Field(min_length=1, max_length=studio_stripe.MAX_URL)
    # Optional so an omission is a 409 terms_required, never a 422.
    terms_accepted: Optional[StrictBool] = None
    auto_renew_accepted: Optional[StrictBool] = None
    terms_version: Optional[StrictStr] = Field(
        default=None, min_length=1, max_length=studio_legal.MAX_VERSION_CHARS)
    privacy_version: Optional[StrictStr] = Field(
        default=None, min_length=1, max_length=studio_legal.MAX_VERSION_CHARS)


class StudioPortalBody(BaseModel):
    """Only the return URL: the Stripe customer always comes from the org row."""

    model_config = ConfigDict(extra="forbid")

    return_url: str = Field(min_length=1, max_length=studio_stripe.MAX_URL)


def _owner_write_actor(
    x_org_id: Optional[str] = Header(default=None),
    x_actor_binding_id: Optional[str] = Header(default=None),
    authz: Optional[str] = Header(default=None, alias="Authorization"),
    x_demo_session: Optional[str] = Header(default=None),
    request: Request = None,
) -> platform_deps.WriteActor:
    """``get_owner_write_org_id``'s exact policy, keeping the verified actor
    binding so the checkout acceptance row names who consented. Live auth
    ignores both org and binding headers (``get_write_actor``)."""
    actor = platform_deps.get_write_actor(
        x_org_id=x_org_id, x_actor_binding_id=x_actor_binding_id,
        authorization=authz, x_demo_session=x_demo_session, request=request)
    if platform_deps.auth_live():
        from .store import active_identity_role  # noqa: PLC0415

        if active_identity_role(actor.org_id, actor.binding_id) != "owner":
            raise HTTPException(403, "only a workspace owner may change add-ons")
    return actor


def _terms_required(exc: studio_legal.TermsRequiredError) -> JSONResponse:
    return JSONResponse(status_code=409, content=exc.body(),
                        headers={"Cache-Control": "no-store"})


@router.get("/account")
def studio_billing_account(
    request: Request,
    org_id: uuid.UUID = Depends(get_org_id),
):
    with db.connection() as conn:
        summary = studio_stripe.account_summary(conn, org_id)
    if not platform_deps.auth_live():
        return summary
    # Display hint only. Read access remains scoped by get_org_id. Both payment
    # routes still authorize independently, including after a role change.
    try:
        owner_org = platform_deps.get_owner_write_org_id(
            None, request.headers.get("authorization"),
            x_demo_session=request.headers.get("x-demo-session"), request=request,
        )
        access = "owner" if owner_org == org_id else "unknown"
    except HTTPException as exc:
        access = "read_only" if exc.status_code == 403 else "unknown"
    except Exception:  # noqa: BLE001 - a role lookup outage must not hide usage
        access = "unknown"
    return JSONResponse({**summary, "billing_access": access},
                        headers={"Cache-Control": "private, no-store"})


def _require_cost_quote() -> None:
    if os.environ.get("STUDIO_COST_QUOTE", "").strip().lower() not in ("1", "true"):
        raise HTTPException(404, "Not Found")


@router.get("/quote", dependencies=[Depends(_require_cost_quote)])
def studio_billing_quote(
    model: str = Query(..., min_length=1, max_length=128),
    input_tokens: int = Query(..., ge=0, le=2_000_000),
    output_tokens: int = Query(..., ge=0, le=2_000_000),
    org_id: uuid.UUID = Depends(get_org_id),
):
    import api_prices
    import studio_paid_turns as paid
    from turn_runner import turn_budget_max_usd

    from . import pricebook, studio_free_grants, studio_stripe

    def cost(name: str) -> Optional[Decimal]:
        # Flat rates: harness providerSpend.ts and gatewayModelPolicy.ts.
        rates = {"gpt-5": ("1.25", "10"), "gpt-4.1": ("2", "8"),
                 "deepseek/deepseek-v4.1-flash": ("0.14", "0.42")}.get(name.removeprefix("openai/"))
        canonical = None if rates else api_prices.normalize_model_id(name)
        if canonical is not None:
            price, _ = api_prices.price_for_model(canonical, prompt_tokens=input_tokens)
            rates = price.input, price.output
        if rates is None:
            return None
        return (Decimal(rates[0]) * input_tokens + Decimal(rates[1]) * output_tokens) / 1_000_000

    base = cost(model)
    if base is None:
        raise HTTPException(422, "Unknown model")
    try:
        fee = Decimal(pricebook.load_pricebook()["management_fee_pct"]) / 100
        cfg = paid.free_grant_config()
    except (ValueError, paid.GrantRefused):
        raise HTTPException(503, "Pricing unavailable") from None
    cap = turn_budget_max_usd()
    low, high, after = min(base, cap), min(base * (1 + fee), cap), None
    # Payer precedence of studio_paid_turns.reserve_turn / ai_budget.
    with db.connection() as conn:
        account = studio_stripe.account_summary(conn, org_id)
        plan = account["plan"]
        if paid._own_key_connected(conn, org_id, account=account):
            source = "own_key"
        elif plan != "none":
            source = "blocked" if plan == "studio_byok" else "stripe_plan"
        elif cfg is None:
            source = "none"
        else:
            grant = studio_free_grants.budget_summary(conn, org_id)
            new = grant["granted_usd"] == 0 and "waitlist" not in grant
            balance = studio_free_grants.GRANT_USD if new else grant["remaining_usd"]
            source = ("free_credit_waitlisted" if "waitlist" in grant
                      else "free_credit" if new or not grant["exhausted"]
                      else "free_credit_held" if paid._any_open_grant_hold(conn, org_id)
                      else "free_credit_exhausted")
    if cfg is not None and plan == "none" and source != "own_key":
        # Grant turns run the server-pinned model with no management fee.
        pinned = cost(cfg.model)
        if pinned is None:
            raise HTTPException(503, "Pricing unavailable")
        low = high = min(pinned, cap, cfg.provider_max_usd)
        after = max(Decimal(0), balance - high) if source == "free_credit" else balance
    return JSONResponse({
        "low_usd": float(low), "high_usd": float(high), "source": source,
        "balance_after_usd": None if after is None else float(after),
    }, headers={"Cache-Control": "private, no-store"})


@router.post("/checkout")
def studio_billing_checkout(
    body: StudioCheckoutBody,
    request: Request,
    actor: platform_deps.WriteActor = Depends(_owner_write_actor),
    _auth: Any = Depends(require_auth_when_live),
):
    try:
        # Current versions and the separate auto-renewal consent, then plan,
        # redirect origins, price and key: all fail before a connection is taken.
        studio_stripe.checkout_terms_gate(
            auto_renew_accepted=body.auto_renew_accepted,
            terms_version=body.terms_version, privacy_version=body.privacy_version)
        studio_stripe.checkout_preflight(body.plan, body.success_url, body.cancel_url)
        ip_digest = studio_legal.client_ip_hash(request)
        with db.connection() as conn:
            return studio_stripe.create_checkout_session(
                conn, actor.org_id, body.plan, success_url=body.success_url,
                cancel_url=body.cancel_url, terms_accepted=body.terms_accepted,
                auto_renew_accepted=body.auto_renew_accepted,
                terms_version=body.terms_version, privacy_version=body.privacy_version,
                ip_hash=ip_digest, actor_binding_id=actor.binding_id)
    except studio_legal.TermsRequiredError as exc:
        return _terms_required(exc)
    except studio_legal.LegalConfigError:
        raise HTTPException(status_code=503, detail="studio legal acceptance unavailable") from None
    except studio_stripe.SubscriptionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except studio_stripe.CheckoutRefused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except studio_stripe.StripeUnavailable:
        raise HTTPException(status_code=503, detail="stripe billing unavailable") from None
    except studio_stripe.StripeRequestError:
        raise HTTPException(status_code=502, detail="stripe refused the request") from None


@router.post("/portal")
def studio_billing_portal(
    body: StudioPortalBody,
    org_id: uuid.UUID = Depends(platform_deps.get_owner_write_org_id),
    _auth: Any = Depends(require_auth_when_live),
):
    try:
        # Redirect origin, key (live refusal) and configuration fail before a
        # connection is taken.
        studio_stripe.portal_preflight(body.return_url)
        with db.connection() as conn:
            session = studio_stripe.create_portal_session(conn, org_id,
                                                          return_url=body.return_url)
    except studio_stripe.CheckoutRefused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except studio_stripe.NoBillingCustomer:
        return JSONResponse(
            status_code=409,
            content={"code": "no_billing_customer",
                     "detail": "No billing account exists for this organization yet."},
            headers={"Cache-Control": "no-store"})
    except studio_stripe.StripeUnavailable:
        raise HTTPException(status_code=503, detail="stripe billing unavailable") from None
    except studio_stripe.StripeRequestError:
        raise HTTPException(status_code=502, detail="stripe refused the request") from None
    return JSONResponse(status_code=200, content=session, headers={"Cache-Control": "no-store"})


def _webhook(raw: bytes, signature: Optional[str]) -> Tuple[int, dict]:
    secret = studio_stripe.resolve_webhook_secret()
    if not secret:
        return 503, {"detail": "stripe webhook secret unavailable"}
    try:
        studio_stripe.verify_webhook_signature(raw, signature, secret)
    except studio_stripe.SignatureError:
        return 400, {"detail": "invalid stripe signature"}
    with db.connection() as conn:
        return studio_stripe.handle_webhook_event(conn, raw, signature, webhook_secret=secret)


@router.post("/webhook")
async def studio_billing_webhook(request: Request,
                                 stripe_signature: Optional[str] = Header(default=None)):
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit()
                                 or int(declared) > studio_stripe.MAX_WEBHOOK_BYTES):
        return JSONResponse(status_code=413, content={"detail": "stripe event too large"})
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > studio_stripe.MAX_WEBHOOK_BYTES:
            return JSONResponse(status_code=413, content={"detail": "stripe event too large"})
        chunks.append(chunk)
    status, content = await run_in_threadpool(_webhook, b"".join(chunks), stripe_signature)
    return JSONResponse(status_code=status, content=content)
