"""/api/trial/*: the New Studio guest trial (P4-S3a). Money path + tenancy wall.

Every route after ``POST /api/trial/start`` authenticates ONLY through the
signed HttpOnly ``leaf_trial`` cookie and serves ONLY the one
``studio_guest_projects`` row it maps to. No route accepts a project, session,
drawing, model, budget, credential or image from the client: request bodies
forbid extra fields and query strings carry nothing but paging. Raw
``/api/projects``, ``/api/sessions``, ``/api/uploads`` and ``/api/author``
stay closed to guests; this router is the only guest door.

``POST /api/trial/claim`` (P4-S4a) is the one dual-credential route: the
signed cookie names the guest and the verified account (``get_write_actor``)
names the org the workspace moves into.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

import deps
import session_fanout
import session_store
import studio_trial
from studio_trial import TrialError

router = APIRouter()

MAX_TURN_TEXT_CHARS = 20000


class StartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turnstile_token: StrictStr = Field(max_length=studio_trial.MAX_TURNSTILE_TOKEN_CHARS)
    # Optional so an omission is a 409 terms_required, never a 422.
    terms_accepted: Optional[StrictBool] = None
    terms_version: Optional[StrictStr] = Field(default=None, min_length=1, max_length=64)
    privacy_version: Optional[StrictStr] = Field(default=None, min_length=1, max_length=64)


class TurnRequest(BaseModel):
    """Text only. project/session/drawing/model/budget/credential/images are
    server-bound, so any such field is a 422, never silently ignored."""

    model_config = ConfigDict(extra="forbid")

    text: StrictStr = Field(min_length=1, max_length=MAX_TURN_TEXT_CHARS)
    request_id: Optional[StrictStr] = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    # The composer's CAD target: a build hint only, never identity, project or budget.
    target: Optional[Literal["branch", "archicad", "revit", "studio"]] = None


class ClaimRequest(BaseModel):
    """Only an optional project name. The guest comes from the signed cookie and
    the org from the verified actor, so guest/project/session/drawing/org/tool
    fields are a 422, never silently ignored."""

    model_config = ConfigDict(extra="forbid")

    project_name: Optional[StrictStr] = Field(default=None, min_length=1, max_length=120)


def _write_actor(request: Request):
    """The exact ``platform/deps.py:get_write_actor`` policy ``POST /api/projects``
    uses: live auth verifies the Auth0 JWT (401), needs an active binding
    (403) with role owner/editor (403) and ignores X-Org-Id; auth off reads
    X-Org-Id (400 when absent). A demo session is always refused (403)."""
    import platform_link  # noqa: PLC0415 - collision-safe package alias

    platform_link.platform_db()
    from leaf_platform import deps as platform_deps  # noqa: PLC0415

    headers = request.headers
    authz = headers.get("authorization")
    return platform_deps.get_write_actor(
        x_org_id=headers.get("x-org-id"),
        x_actor_binding_id=headers.get("x-actor-binding-id"),
        authorization=authz,
        x_demo_session=headers.get("x-demo-session"),
        request=request,
    )


def _no_store(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    return response


def _json(status_code: int, body: Any) -> JSONResponse:
    return _no_store(JSONResponse(status_code=status_code, content=body))  # type: ignore[return-value]


def _refusal(exc: TrialError) -> JSONResponse:
    return _json(exc.status_code, exc.body())


def _cookie(request: Request) -> Optional[str]:
    return request.cookies.get(studio_trial.COOKIE_NAME)


def _secure(request: Request) -> bool:
    return request.url.scheme == "https" or deps.auth_live()


def _owned_session(cfg: studio_trial.TrialConfig, binding: studio_trial.Binding) -> None:
    """The bound session must still be the Trial Service Org's project session."""
    sess = session_store.get_session(binding.session_id)
    if (sess is None or str(sess.get("tenant_id")) != cfg.org_id
            or str(sess.get("project_id")) != binding.project_id):
        raise TrialError(404, "trial_workspace_missing", "the trial workspace is unavailable")


# --------------------------------------------------------------------------- #
# POST /api/trial/start
# --------------------------------------------------------------------------- #
@router.post("/api/trial/start")
def start(req: StartRequest, request: Request):
    try:
        cfg = studio_trial.load_config()
        existing = studio_trial.existing_start(cfg, _cookie(request))
        if existing is not None:
            return _json(200, studio_trial.workspace_body(
                existing.guest_id, existing.workspace, existing.credit))
        result = studio_trial.start_trial(
            cfg, turnstile_token=req.turnstile_token,
            remote_ip=studio_trial.client_ip(request),
            terms_accepted=req.terms_accepted, terms_version=req.terms_version,
            privacy_version=req.privacy_version)
    except TrialError as exc:
        return _refusal(exc)
    response = _json(201, studio_trial.workspace_body(
        result.guest_id, result.workspace, result.credit))
    response.headers.append(
        "set-cookie", studio_trial.cookie_header(result.cookie or "", secure=_secure(request)))
    return response


# --------------------------------------------------------------------------- #
# GET /api/trial/me
# --------------------------------------------------------------------------- #
@router.get("/api/trial/me")
def me(request: Request):
    try:
        cfg, binding = studio_trial.authenticate(_cookie(request))
        credit = studio_trial.services().ledger.credit(binding.guest_id, cfg.min_turn_usd)
    except TrialError as exc:
        return _refusal(exc)
    return _json(200, studio_trial.workspace_body(
        binding.guest_id, studio_trial._workspace_of(binding), credit))


# --------------------------------------------------------------------------- #
# GET /api/trial/drawing and /api/trial/versions (read-only, bound ids only)
# --------------------------------------------------------------------------- #
@router.get("/api/trial/drawing")
def drawing(request: Request):
    try:
        cfg, binding = studio_trial.authenticate(_cookie(request))
        result = studio_trial.services().read_drawing(cfg, binding)
    except TrialError as exc:
        return _refusal(exc)
    if isinstance(result, Response):
        return _no_store(result)
    intake = result.get("intake") if isinstance(result, dict) else None
    if intake is None:
        return _refusal(TrialError(502, "trial_drawing_unavailable",
                                   "the sample drawing is unavailable", retryable=True))
    # The served head's version id and seq, so the header shows v2 after a new blank drawing.
    head = {key: result[key] for key in ("version_id", "seq")
            if isinstance(result, dict) and result.get(key) is not None}
    return _json(200, {"drawing_id": binding.drawing_id, **head, "intake": intake})


@router.get("/api/trial/versions")
def versions(request: Request):
    try:
        cfg, binding = studio_trial.authenticate(_cookie(request))
        body = studio_trial.services().read_versions(cfg, binding)
    except TrialError as exc:
        return _refusal(exc)
    return _json(200, {"project_id": binding.project_id, **body})


# --------------------------------------------------------------------------- #
# POST /api/trial/turns (metered)
# --------------------------------------------------------------------------- #
@router.post("/api/trial/turns")
def turns(req: TurnRequest, request: Request):
    try:
        cfg, binding = studio_trial.authenticate(_cookie(request))
        digest = studio_trial.ip_hash(studio_trial.client_ip(request))
        started = studio_trial.start_trial_turn(
            cfg, binding, text=req.text, request_id=req.request_id, ip_digest=digest,
            target=req.target)
    except TrialError as exc:
        return _refusal(exc)
    return _json(202, {"turn_id": started.turn_id, "session_id": started.session_id,
                       "hold_usd": studio_trial.usd(started.hold_usd)})


# --------------------------------------------------------------------------- #
# GET /api/trial/builds/{id}/manifest and POST .../test-run (guest's own staged build)
# --------------------------------------------------------------------------- #
def _build_principal(token: Optional[str], change_set_id: str):
    cfg, binding = _authenticate_owned(token)
    return studio_trial.trial_build_principal(cfg, binding, change_set_id)


@router.get("/api/trial/builds/{change_set_id}/manifest")
async def build_manifest(change_set_id: str, request: Request):
    """The Test tool palette's tool.json for a build the guest's own conversation staged."""
    from routers import author as author_routes  # noqa: PLC0415

    try:
        principal = await asyncio.to_thread(_build_principal, _cookie(request), change_set_id)
    except TrialError as exc:
        return _refusal(exc)
    return _no_store(await asyncio.to_thread(
        author_routes.stage_manifest_route, change_set_id, principal))


@router.post("/api/trial/builds/{change_set_id}/test-run")
async def build_test_run(change_set_id: str, request: Request):
    """Run the guest's own STAGED build in the host emulator. No publish, no launch."""
    from routers import author as author_routes  # noqa: PLC0415

    try:
        principal = await asyncio.to_thread(_build_principal, _cookie(request), change_set_id)
    except TrialError as exc:
        return _refusal(exc)
    return _no_store(await author_routes.stage_test_run(change_set_id, request, tenant=principal))


# --------------------------------------------------------------------------- #
# POST /api/trial/claim (signed cookie + verified account; tenancy)
# --------------------------------------------------------------------------- #
@router.post("/api/trial/claim")
def claim(request: Request, req: Optional[ClaimRequest] = None,
          actor: Any = Depends(_write_actor)):
    """Move the cookie's ONE trial workspace (project, sample drawing, plugin
    versions; never the conversation) into the caller's org. The cookie is
    left in place: a claimed guest is refused by every other trial route, and a
    retry by the same org replays the recorded claim."""
    try:
        cfg = studio_trial.load_config()
        result = studio_trial.claim_trial(
            cfg, _cookie(request), org_id=str(actor.org_id),
            binding_id=None if actor.binding_id is None else str(actor.binding_id),
            project_name=req.project_name if req is not None else None)
    except TrialError as exc:
        return _refusal(exc)
    return _json(200, result.to_dict())


# --------------------------------------------------------------------------- #
# GET /api/trial/transcript and /api/trial/stream (bound session only)
# --------------------------------------------------------------------------- #
@router.get("/api/trial/transcript")
def transcript(request: Request, limit: int = 0):
    from routers.sessions import TRANSCRIPT_DEFAULT_LIMIT, TRANSCRIPT_MAX_LIMIT  # noqa: PLC0415

    try:
        cfg, binding = studio_trial.authenticate(_cookie(request))
        _owned_session(cfg, binding)
    except TrialError as exc:
        return _refusal(exc)
    wanted = limit if limit > 0 else TRANSCRIPT_DEFAULT_LIMIT
    clamped = max(1, min(int(wanted), TRANSCRIPT_MAX_LIMIT))
    return _json(200, {"session_id": binding.session_id,
                       "events": session_store.recent_events(binding.session_id, clamped)})


def _authenticate_owned(token: Optional[str]):
    cfg, binding = studio_trial.authenticate(token)
    _owned_session(cfg, binding)
    return cfg, binding


@router.get("/api/trial/stream")
async def stream(request: Request, after_seq: int = 0):
    """The bound session's SSE, same framing and cadence as /api/sessions/{id}/stream."""
    from routers.sessions import (  # noqa: PLC0415
        STREAM_DEADLINE_S, STREAM_PING_S, STREAM_POLL_S,
    )

    token = _cookie(request)
    try:
        _cfg, binding = await asyncio.to_thread(_authenticate_owned, token)
    except TrialError as exc:
        return _refusal(exc)
    session_id = binding.session_id

    async def event_stream():
        deadline = time.time() + STREAM_DEADLINE_S
        last_activity = time.time()
        async with session_fanout.subscribe(
            session_id, max(0, int(after_seq)), read=session_store.events_after,
            poll_s=STREAM_POLL_S,
        ) as subscription:
            while time.time() < deadline:
                tick_started = time.monotonic()
                events = await subscription.next_batch(
                    timeout=min(STREAM_POLL_S, max(0, deadline - time.time())))
                if events is None or time.time() >= deadline:
                    break
                try:
                    # Re-check every tick: a claimed or expired guest stops here.
                    await asyncio.to_thread(_authenticate_owned, token)
                except TrialError:
                    break
                if events:
                    for ev in events:
                        yield f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n"
                    last_activity = time.time()
                elif time.time() - last_activity >= STREAM_PING_S:
                    yield ": ping\n\n"
                    last_activity = time.time()
                await asyncio.sleep(min(
                    max(0, STREAM_POLL_S - (time.monotonic() - tick_started)),
                    max(0, deadline - time.time())))

    return _no_store(StreamingResponse(event_stream(), media_type="text/event-stream"))
