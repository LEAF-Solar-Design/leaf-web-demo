"""Shared drawing comment pins (Full Studio COL-02).

Tenancy and membership use the same path as the canonical project drawing
routes: ``project_drawings._headers`` rejects mismatched org or project
headers, and ``solar_project_context._access`` resolves the verified caller's
org and identity binding and re-reads project membership. Viewing members
(any project role) may list, create a pin and reply, so those routes use the
read access path; resolve and reopen need the drawing write roles (write=True).
Deleting a pin or reply is the author's alone, checked by the store. The store
re-reads membership inside its own transaction, so no selector ever comes from
the client. Cross-tenant and unknown projects are 404, same-tenant
non-members are 403. Responses are never cached.
"""
from __future__ import annotations

import logging
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictStr

import deps
import solar_project_context as service
from envelopes import ErrorCode, err_envelope, with_envelope_fields
from routers import project_drawings
from leaf_platform import drawing_comments as store
from leaf_platform import project_lifecycle as lifecycle

router = APIRouter()
_LOG = logging.getLogger(__name__)
_NO_STORE = {"Cache-Control": "no-store"}
_BASE = "/api/projects/{project_id}/drawings/{drawing_id}/comments"


class AnchorIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["object", "point"]
    handle: Optional[StrictStr] = Field(default=None, min_length=1, max_length=18)
    x: StrictFloat = Field(ge=-store.MAX_COORD, le=store.MAX_COORD, allow_inf_nan=False)
    y: StrictFloat = Field(ge=-store.MAX_COORD, le=store.MAX_COORD, allow_inf_nan=False)
    label: Optional[StrictStr] = Field(default=None, max_length=store.MAX_LABEL)


class PinIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    anchor: AnchorIn
    body: StrictStr = Field(min_length=1, max_length=store.MAX_BODY)


class ReplyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: StrictStr = Field(min_length=1, max_length=store.MAX_BODY)


def _refusal(status: int, reason: str, message: str, retry: bool = False) -> JSONResponse:
    code = ErrorCode.FORBIDDEN if status == 403 else (
        ErrorCode.INTERNAL if status >= 500 else ErrorCode.BAD_PARAMS)
    body = err_envelope(code, message, retry)
    body["error"]["reason_code"] = reason
    return JSONResponse(content=body, status_code=status, headers=_NO_STORE)


def _run(tenant, project_id, drawing_id, org_header, project_header, call, *,
         write: bool, status: int = 200):
    """Authorize through the drawing-route path, then run one store call."""
    def operation():
        project_drawings._headers(tenant, project_id, org_header, project_header)
        org_id, actor = service._access(tenant, project_id, write=write)
        try:
            result = call(org_id, project_id, drawing_id, actor)
        except lifecycle.LifecycleUnavailable:
            return _refusal(404, "COMMENT_NOT_FOUND", "Comment or drawing not found.")
        except lifecycle.LifecycleForbidden:
            return _refusal(403, "COMMENT_FORBIDDEN", "Your project role cannot change this comment.")
        except lifecycle.LifecycleConflict:
            return _refusal(409, "COMMENT_CONFLICT", "The project is archived or the comment limit is reached.")
        except ValueError:
            return _refusal(422, "COMMENT_INVALID", "Comment request is invalid.")
        except Exception as error:  # noqa: BLE001 - fail closed, never echo store text
            _LOG.warning("drawing_comments_store_unavailable exception_type=%s", type(error).__name__)
            return _refusal(503, "COMMENT_STORE_UNAVAILABLE", "Comments are unavailable. Try again.", True)
        return JSONResponse(status_code=status, content=with_envelope_fields(result), headers=_NO_STORE)
    return project_drawings._dispatch(operation)


@router.get(_BASE)
def list_comments(project_id: UUID, drawing_id: UUID,
                  status: Literal["open", "resolved", "all"] = "open",
                  cursor: Optional[str] = Query(default=None, pattern=r"^[0-9]{1,7}$"),
                  limit: int = Query(default=store.PAGE_DEFAULT, ge=1, le=store.PAGE_MAX),
                  tenant=Depends(deps.require_active_tenant),
                  x_org_id: Optional[UUID] = Header(default=None),
                  x_project_id: Optional[UUID] = Header(default=None)):
    after = int(cursor) if cursor is not None else None
    return _run(tenant, project_id, drawing_id, x_org_id, x_project_id,
                lambda *scope: store.list_pins(*scope, status=status, cursor=after, limit=limit),
                write=False)


@router.post(_BASE, status_code=201)
def create_comment(project_id: UUID, drawing_id: UUID, req: PinIn,
                   tenant=Depends(deps.require_active_tenant),
                   x_org_id: Optional[UUID] = Header(default=None),
                   x_project_id: Optional[UUID] = Header(default=None)):
    anchor = req.anchor.model_dump()
    return _run(tenant, project_id, drawing_id, x_org_id, x_project_id,
                lambda *scope: {"pin": store.create_pin(*scope, anchor=anchor, body=req.body)},
                write=False, status=201)


@router.post(_BASE + "/{pin_id}/replies", status_code=201)
def reply_to_comment(project_id: UUID, drawing_id: UUID, pin_id: UUID, req: ReplyIn,
                     tenant=Depends(deps.require_active_tenant),
                     x_org_id: Optional[UUID] = Header(default=None),
                     x_project_id: Optional[UUID] = Header(default=None)):
    return _run(tenant, project_id, drawing_id, x_org_id, x_project_id,
                lambda *scope: store.add_reply(*scope, pin_id, body=req.body),
                write=False, status=201)


def _status_route(new_status: str):
    def route(project_id: UUID, drawing_id: UUID, pin_id: UUID,
              tenant=Depends(deps.require_active_tenant),
              x_org_id: Optional[UUID] = Header(default=None),
              x_project_id: Optional[UUID] = Header(default=None)):
        return _run(tenant, project_id, drawing_id, x_org_id, x_project_id,
                    lambda *scope: {"pin": store.set_status(*scope, pin_id, new_status)},
                    write=True)
    return route


router.post(_BASE + "/{pin_id}/resolve", name="resolve_comment")(_status_route("resolved"))
router.post(_BASE + "/{pin_id}/reopen", name="reopen_comment")(_status_route("open"))


@router.delete(_BASE + "/{pin_id}", dependencies=[Depends(project_drawings._no_delete_body)])
def delete_comment(project_id: UUID, drawing_id: UUID, pin_id: UUID,
                   tenant=Depends(deps.require_active_tenant),
                   x_org_id: Optional[UUID] = Header(default=None),
                   x_project_id: Optional[UUID] = Header(default=None)):
    return _run(tenant, project_id, drawing_id, x_org_id, x_project_id,
                lambda *scope: store.delete_pin(*scope, pin_id), write=False)


@router.delete(_BASE + "/{pin_id}/replies/{reply_id}",
               dependencies=[Depends(project_drawings._no_delete_body)])
def delete_reply(project_id: UUID, drawing_id: UUID, pin_id: UUID, reply_id: UUID,
                 tenant=Depends(deps.require_active_tenant),
                 x_org_id: Optional[UUID] = Header(default=None),
                 x_project_id: Optional[UUID] = Header(default=None)):
    return _run(tenant, project_id, drawing_id, x_org_id, x_project_id,
                lambda *scope: store.delete_reply(*scope, pin_id, reply_id), write=False)
