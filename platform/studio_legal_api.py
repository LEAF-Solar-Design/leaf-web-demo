"""HTTP route for Studio Terms/Privacy acceptance (new Studio P6-S1a), under /api.

* ``POST /api/studio/legal/accept`` records an account's sign-up acceptance.
  Auth is ``get_write_actor``: the same verified Auth0 JWT and active
  owner/editor binding policy as ``POST /api/projects``. It fails closed with
  409 ``{"code": "terms_required"}`` unless ``terms_accepted`` is exactly true
  and every supplied version is the current one.
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from . import db, studio_legal
from . import deps as platform_deps

router = APIRouter(prefix="/studio/legal", tags=["studio-legal"])


class StudioLegalAcceptBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    context: Literal["signup"] = "signup"
    terms_accepted: Optional[StrictBool] = None
    terms_version: Optional[StrictStr] = Field(
        default=None, min_length=1, max_length=studio_legal.MAX_VERSION_CHARS)
    privacy_version: Optional[StrictStr] = Field(
        default=None, min_length=1, max_length=studio_legal.MAX_VERSION_CHARS)


def _no_store(status_code: int, content: Any) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=content,
                        headers={"Cache-Control": "no-store"})


def terms_required_response(exc: studio_legal.TermsRequiredError) -> JSONResponse:
    return _no_store(409, exc.body())


@router.post("/accept")
def studio_legal_accept(body: StudioLegalAcceptBody, request: Request,
                        actor: Any = Depends(platform_deps.get_write_actor)):
    try:
        if body.terms_accepted is not True:
            raise studio_legal.TermsRequiredError(studio_legal.TERMS_REQUIRED_MESSAGE)
        studio_legal.validate_versions(body.terms_version, body.privacy_version)
        ip_digest = studio_legal.client_ip_hash(request)
        with db.connection() as conn:
            record = studio_legal.record_acceptance(
                conn, principal_kind="org", principal_id=str(actor.org_id),
                context="signup", terms_version=body.terms_version,
                privacy_version=body.privacy_version, auto_renew_accepted=False,
                ip_hash=ip_digest, actor_binding_id=actor.binding_id)
    except studio_legal.TermsRequiredError as exc:
        return terms_required_response(exc)
    except studio_legal.LegalConfigError:
        return _no_store(503, {"detail": "studio legal acceptance unavailable"})
    return _no_store(201, record)
