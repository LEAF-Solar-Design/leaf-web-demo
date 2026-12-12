"""Studio support. No access until two distinct role digests are configured."""

import hashlib
import json
import os
import re
import secrets
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool

import deps
import studio_ticket_store as store


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(
    prefix="/api/studio", tags=["tickets"], dependencies=[Depends(private)]
)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Report(Input):
    request_id: UUID
    report: str = Field(min_length=1, max_length=2000)


class Feedback(Input):
    version: int = Field(gt=0)
    worked: StrictBool
    comment: str = Field(default="", max_length=1000)


Commit = Annotated[str, Field(pattern="^[0-9a-f]{40}$")]


class Change(Input):
    version: int = Field(gt=0)
    action: Literal["claim", "return", "goal", "submit", "release"]
    candidate: Commit | None = None
    live_sha: Commit | None = None
    submission: str = Field(default="", max_length=256)
    instructions: str = Field(default="", max_length=1000)
    evidence: str = Field(default="", max_length=1000)


def enabled():
    worker, reviewer = (
        os.getenv(key, "")
        for key in ("STUDIO_TICKET_WORKER_SHA256", "STUDIO_GOAL_REVIEWER_SHA256")
    )
    return worker != reviewer and all(
        re.fullmatch("[0-9a-f]{64}", value) for value in (worker, reviewer)
    )


def eligible(tenant):
    return (
        isinstance(tenant, deps.TenantContext)
        and tenant.authority_resolved
        and not tenant.verified_demo
        and not tenant.backedge
        and isinstance(tenant.subject, str)
        and bool(tenant.subject.strip())
        and bool(tenant.tenant_id.strip())
    )


def owner(tenant=Depends(deps.require_active_tenant)):
    if not enabled() or not eligible(tenant):
        raise HTTPException(403, "Individual account required")
    return hashlib.sha256(
        json.dumps([tenant.tenant_id, tenant.subject]).encode()
    ).hexdigest()


def check_role(request, key):
    parts = request.headers.get("authorization", "").split()
    if (
        not enabled()
        or len(parts) != 2
        or parts[0].lower() != "bearer"
        or len(parts[1]) < 32
        or not secrets.compare_digest(
            hashlib.sha256(parts[1].encode()).hexdigest(), os.environ[key]
        )
    ):
        raise HTTPException(403, "Support role required")


def worker(request: Request):
    check_role(request, "STUDIO_TICKET_WORKER_SHA256")


def reviewer(request: Request):
    check_role(request, "STUDIO_GOAL_REVIEWER_SHA256")


class Review(Input):
    decision: Literal["planned", "deferred"]
    version: int = Field(gt=0)
    note: str = Field(min_length=1, max_length=500)


Owner = Annotated[str, Depends(owner)]


@router.get("/tickets")
def inbox(account: Owner):
    return store.inbox(account)


@router.post("/tickets")
def create(account: Owner, body: Report):
    return store.create(account, body)


@router.post("/tickets/{ticket}/feedback")
def feedback(account: Owner, ticket: UUID, body: Feedback):
    return store.feedback(account, str(ticket), body)


@router.get("/ticket-work", dependencies=[Depends(worker)])
def queue():
    return store.queue()


@router.post("/ticket-work/{ticket}", dependencies=[Depends(worker)])
def advance(ticket: UUID, body: Change):
    return store.advance(str(ticket), body)


@router.get("/ticket-goals", dependencies=[Depends(reviewer)])
def goals():
    return store.goals()


@router.post("/ticket-goals/{ticket}", dependencies=[Depends(reviewer)])
def review(ticket: UUID, body: Review):
    return store.review(str(ticket), body)
