"""Short-lived, user-bound handoffs from Studio Lite to Full review."""

import os
import secrets
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from . import db, deps, store


def _enabled() -> None:
    if os.getenv("STUDIO_VIEW_RECORDS", "").strip().lower() not in ("1", "true"):
        raise HTTPException(404, "Not Found")


def _actor(request: Request, response: Response, authorization: str | None = Header(None)):
    if not deps.auth_live() or not authorization or "x-guest-session" in request.headers:
        raise HTTPException(401, "Sign in to use view records")
    deps._check_demo(None, authorization, request, deny=True)
    binding = deps._verified_identity(authorization)
    response.headers["Cache-Control"] = "private, no-store"
    return binding.platform_tenant_id, binding.platform_user_id


router = APIRouter(prefix="/view-records", dependencies=[Depends(_enabled)])

Identifier = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[^\s\x00]+$")]
CameraKey = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,31}$")]
Coordinate = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=-1e12, le=1e12)]


class View(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["2d", "3d"]
    camera: dict[CameraKey, Coordinate] | None = Field(default=None, max_length=32)


class CreateRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: UUID
    drawing_id: Identifier | None = None
    version_id: Identifier | None = None
    view: View


class RedeemRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


@router.post("")
def create_record(body: CreateRecord, actor=Depends(_actor)):
    org, user = actor
    if store.get_project(org, body.project_id) is None:
        raise HTTPException(404, "project not found")
    token = secrets.token_urlsafe(32)
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO view_records "
            "(token_hash, org_id, user_id, project_id, drawing_id, version_id, view_json) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING expires_at",
            (sha256(token.encode()).hexdigest(), org, user, body.project_id,
             body.drawing_id, body.version_id, Jsonb(body.view.model_dump(exclude_none=True))),
        )
        expires_at = cur.fetchone()["expires_at"]
    base = os.getenv("LEAF_APP_PUBLIC_BASE_URL", "https://studio.leafautomation.ai").rstrip("/")
    return {"token": token, "url": f"{base}/open?view={token}", "expires_at": expires_at}


@router.post("/redeem")
def redeem_record(body: RedeemRecord, actor=Depends(_actor)):
    org, user = actor
    scope = (sha256(body.token.encode()).hexdigest(), org, user)
    with db.cursor() as cur:
        # A competing UPDATE rechecks redeemed_at after the winner commits.
        cur.execute(
            "UPDATE view_records SET redeemed_at = clock_timestamp() "
            "WHERE token_hash = %s AND org_id = %s AND user_id = %s "
            "AND redeemed_at IS NULL AND expires_at > clock_timestamp() "
            "RETURNING project_id, drawing_id, version_id, view_json AS view",
            scope,
        )
        record = cur.fetchone()
        if record is None:
            cur.execute(
                "SELECT 1 FROM view_records WHERE token_hash = %s AND org_id = %s AND user_id = %s",
                scope,
            )
            if cur.fetchone() is None:
                raise HTTPException(404, "view record not found")
            raise HTTPException(410, "view record expired or already redeemed")
    return {**record, "open_mode": "review"}
