"""Studio trial operations. Reads use the ops gate, writes require an operator."""
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictBool

import operator_deps
import platform_link
import studio_paid_turns
from envelopes import ErrorCode, err_envelope, error_response, with_envelope_fields
from .ops import _require_ops

router = APIRouter(prefix="/api/admin/studio-trial")


class EmailSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paused: StrictBool


def _ceiling():
    config = studio_paid_turns.free_grant_config()
    return config.daily_usd if config else None


def _unavailable():
    return error_response(ErrorCode.INTERNAL, "Studio trial data unavailable",
                          retryable=True, status_code=503)


@router.get("/summary")
def summary(x_ops_secret: Optional[str] = Header(default=None)) -> Any:
    gate = _require_ops(x_ops_secret)
    if gate is not None:
        return gate
    try:
        with platform_link.platform_db().connection() as conn:
            from leaf_platform import studio_free_grants as grants

            return with_envelope_fields(grants.admin_summary(conn, _ceiling()))
    except Exception:
        return _unavailable()


@router.get("/waitlist")
def waitlist(limit: int = Query(50, ge=1, le=200), cursor: str = Query("", max_length=256),
             x_ops_secret: Optional[str] = Header(default=None)) -> Any:
    gate = _require_ops(x_ops_secret)
    if gate is not None:
        return gate
    try:
        with platform_link.platform_db().connection() as conn:
            from leaf_platform import studio_free_grants as grants

            try:
                return with_envelope_fields(grants.admin_waitlist(conn, limit, cursor))
            except grants.InvalidWaitlistCursor:
                return error_response(ErrorCode.BAD_PARAMS, "Invalid waitlist cursor",
                                      retryable=False, status_code=422)
    except Exception:
        return _unavailable()


@router.get("/daily")
def daily(days: int = Query(30, ge=1, le=90),
          x_ops_secret: Optional[str] = Header(default=None)) -> Any:
    gate = _require_ops(x_ops_secret)
    if gate is not None:
        return gate
    try:
        with platform_link.platform_db().connection() as conn:
            from leaf_platform import studio_free_grants as grants

            return grants.admin_daily(conn, days)
    except Exception:
        return _unavailable()


@router.get("/notices")
def notices(x_ops_secret: Optional[str] = Header(default=None)) -> Any:
    gate = _require_ops(x_ops_secret)
    if gate is not None:
        return gate
    try:
        with platform_link.platform_db().connection() as conn:
            from leaf_platform import studio_free_grants as grants

            return grants.admin_notices(conn, _ceiling())
    except Exception:
        return _unavailable()


@router.post("/admission-emails")
def admission_emails(body: EmailSettings,
                     _operator: operator_deps.OperatorContext = Depends(operator_deps.require_operator)) -> Any:
    try:
        with platform_link.platform_db().connection() as conn:
            from leaf_platform import studio_free_grants as grants

            with conn.transaction():
                grants.set_admission_emails_paused(conn, body.paused)
                settings = grants.email_settings(conn)
            if settings["updated_at"] is not None:
                settings["updated_at"] = settings["updated_at"].astimezone(timezone.utc)
            return with_envelope_fields(settings)
    except Exception:
        return _unavailable()


@router.post("/waitlist/{org_id}/resend-email")
def resend_email(org_id: UUID,
                 _operator: operator_deps.OperatorContext = Depends(operator_deps.require_operator)) -> Any:
    try:
        with platform_link.platform_db().connection() as conn:
            from leaf_platform import studio_free_grants as grants

            queued = grants.resend_admission_email(conn, org_id)
    except Exception:
        return _unavailable()
    if queued is None:
        return error_response(ErrorCode.BAD_PARAMS, "Admitted organization not found",
                              retryable=False, status_code=404)
    if isinstance(queued, datetime):
        body = err_envelope(
            ErrorCode.QUOTA_EXCEEDED,
            "Today's delivery attempts for this account are used up. Try again after the daily reset.",
            retryable=False,
        )
        body["resets_at"] = studio_paid_turns.iso_utc(queued)
        return JSONResponse(status_code=409, content=body)
    return with_envelope_fields({"queued": queued})
