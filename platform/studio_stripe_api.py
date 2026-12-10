"""HTTP routes for Studio Stripe billing (new Studio P4-S5), mounted under /api.

* ``GET  /api/studio/billing/account``  caller org's plan, status and usage.
* ``POST /api/studio/billing/checkout`` owner-only; a Stripe Checkout URL.
* ``POST /api/studio/billing/webhook``  Stripe only. No Auth0: the request is
  authenticated by its ``Stripe-Signature`` over the exact raw bytes, checked
  before any database connection is taken. Bodies over 1 MiB are refused
  while streaming, so a large body never sits in memory.
"""
from __future__ import annotations

import uuid
from typing import Any, Literal, Optional, Tuple

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from . import db, studio_stripe
from . import deps as platform_deps
from .deps import get_org_id, require_auth_when_live

router = APIRouter(prefix="/studio/billing", tags=["studio-billing"])


class StudioCheckoutBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan: Literal["studio_byok", "studio_usage"]
    success_url: str = Field(min_length=1, max_length=studio_stripe.MAX_URL)
    cancel_url: str = Field(min_length=1, max_length=studio_stripe.MAX_URL)


@router.get("/account")
def studio_billing_account(org_id: uuid.UUID = Depends(get_org_id)):
    with db.connection() as conn:
        return studio_stripe.account_summary(conn, org_id)


@router.post("/checkout")
def studio_billing_checkout(
    body: StudioCheckoutBody,
    org_id: uuid.UUID = Depends(platform_deps.get_owner_write_org_id),
    _auth: Any = Depends(require_auth_when_live),
):
    try:
        # Plan, redirect origins, price and key fail before a connection is taken.
        studio_stripe.checkout_preflight(body.plan, body.success_url, body.cancel_url)
        with db.connection() as conn:
            return studio_stripe.create_checkout_session(
                conn, org_id, body.plan, success_url=body.success_url,
                cancel_url=body.cancel_url)
    except studio_stripe.CheckoutRefused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except studio_stripe.StripeUnavailable:
        raise HTTPException(status_code=503, detail="stripe billing unavailable") from None
    except studio_stripe.StripeRequestError:
        raise HTTPException(status_code=502, detail="stripe refused the request") from None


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
