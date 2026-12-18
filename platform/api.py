"""HTTP API for the canonical Project/Job entity (FastAPI APIRouter).

Self-contained router — NOT mounted into server/app.py here (a sibling owns that
file). Integration is one line, documented in platform/README.md:

    from platform.api import router as platform_router   # (or the leaf_platform alias)
    app.include_router(platform_router)

Org is resolved by deps.get_org_id (dev: X-Org-Id header). A resource not owned by
the caller's org yields HTTP 404, never 403 (a 403 would leak existence).
"""
from __future__ import annotations

import hmac
import logging
import os
import uuid
from datetime import datetime
from typing import Any, Dict, Literal, NamedTuple, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.concurrency import run_in_threadpool

from . import (arlo_lab, arlo_review, billing, deps as platform_deps, entitlements, project_lifecycle, project_materials,
               store, unit_economics)
from .deps import (get_org_id, get_review_binding_id, get_write_binding_id, get_write_org_id,
                   require_auth_when_live)
from .models import JOB_KINDS, TIERS
from .mutation_fence import drawing_mutation_refusal_guard, fence_refusal_message
from .offboard import (OrgNotFound, PurgeHook, StripeCancelHook, default_blob_purge_hook,
                       default_key_purge_hook, default_stripe_cancel_hook, offboard_org)
from . import org_export
from . import billing_statement, db, tenant_cost_store
from . import org_invitations
from .pricebook import load_pricebook

# Archive checks belong to the mutation transaction, after the project lock.
# A router dependency releases that lock before the writer and also intercepts
# authorized lifecycle receipt replays.
router = APIRouter(prefix="/api", tags=["platform"])
from .binding_grant_issuance import router as binding_grant_router
router.include_router(binding_grant_router)
from .workspace_scope import router as workspace_scope_router
router.include_router(workspace_scope_router)
from .studio_byok_api import router as studio_byok_router
router.include_router(studio_byok_router)
from .studio_stripe_api import router as studio_stripe_router
router.include_router(studio_stripe_router)
from .studio_full import router as studio_full_router
router.include_router(studio_full_router)
from .view_records import router as view_records_router
router.include_router(view_records_router)
from .studio_account_api import router as studio_account_router
router.include_router(studio_account_router)
from .studio_legal_api import router as studio_legal_router
router.include_router(studio_legal_router)
LOGGER = logging.getLogger(__name__)


def upload_import_mutations_enabled() -> bool:
    """Return true only for an explicit upload/import activation."""
    return os.environ.get("LEAF_UPLOAD_IMPORT_MUTATIONS_ENABLED", "0") == "1"


# --------------------------------------------------------------------------- #
# request bodies
# --------------------------------------------------------------------------- #
class CreateOrgBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    tier: Optional[str] = None
    # DEV SEAM (contract/BILLING.md §6): with auth OFF, a caller may bootstrap
    # the org WITH its identity binding so cross-repo harnesses can exercise the
    # billing org-resolve path. With LEAF_AUTH_LIVE=1 a client-supplied identity
    # is never trusted — the route 422s if these are present.
    external_subject: Optional[str] = Field(default=None, min_length=1, max_length=500)
    external_authority: str = Field(default="auth0", min_length=1, max_length=100)


class CreateFromTemplateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    template_id: str


class CreateProjectBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class CreateOrgInvitationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: Optional[str] = Field(default=None, max_length=80)

    @field_validator("label")
    @classmethod
    def validate_label(cls, value):
        return org_invitations.validate_label(value)


class AcceptOrgInvitationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str

    @field_validator("token", mode="before")
    @classmethod
    def validate_token(cls, value):
        if not org_invitations.valid_token(value):
            raise HTTPException(400, "invalid invitation token")
        return value


class EnsureProjectRepositoryAuthorityBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RegisterArloExampleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    example_version: str = Field(min_length=1, max_length=32)


class ReviseArloInputBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    patch: Dict[str, Any]


class CreateBlankProjectBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)


class InviteProjectMemberBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    binding_id: uuid.UUID
    role: Literal["owner", "editor", "reviewer", "read_only"]


class SetIdentityDisplayNameBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: Optional[str] = Field(max_length=400)

    @field_validator("display_name")
    @classmethod
    def validate_display_name(cls, value):
        return project_lifecycle.normalize_display_name(value)


class SetAddonModeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: str
    byo_ref: Optional[str] = None


class PutProjectFileBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=512)
    media_type: str = Field(min_length=3, max_length=200)
    content: str = Field(max_length=1_048_576)
    expected_revision: Optional[int] = Field(default=None, strict=True, ge=0, le=2147483646)
    expected_file_id: Optional[uuid.UUID] = None


class CloneProjectBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)


class RenameProjectBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)


class AccountUploadSourceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["account_upload"]
    drawing_id: str
    version: int = Field(ge=1)

    @field_validator("drawing_id")
    @classmethod
    def validate_drawing_id(cls, value: str) -> str:
        if store.is_account_upload_source_id(value):
            return value
        raise ValueError(
            "drawing_id must be a canonical UUID or legacy u-<10 lowercase hex>")


class ImportDrawingVersionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: AccountUploadSourceBody
    name: str = Field(min_length=1, max_length=200)


class CreateJobBody(BaseModel):
    kind: str
    tool: Optional[str] = None
    params: Optional[Dict[str, Any]] = None


class CreateBuiltToolBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=128)
    manifest: Dict[str, Any]
    version: Optional[str] = Field(default=None, min_length=1, max_length=64)
    source_ref: Optional[str] = Field(default=None, min_length=1, max_length=256)
    provenance: Optional[Dict[str, Any]] = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("name must not be blank")
        return stripped


class CanonicalRecordBody(BaseModel):
    payload: Dict[str, Any]
    operation_type: Optional[str] = Field(default=None, min_length=1, max_length=100)
    parent_operation_ids: list[uuid.UUID] = Field(default_factory=list)
    branch_name: Optional[str] = Field(default=None, min_length=1, max_length=200)


class ShareGrantBody(BaseModel):
    role: str = "reviewer"
    ttl_seconds: int = 86400


class ShareTokenBody(BaseModel):
    token: str


class SnapshotDiffBody(BaseModel):
    left_snapshot_id: uuid.UUID
    right_snapshot_id: uuid.UUID


class ComplianceRunBody(BaseModel):
    inputs: Dict[str, Any]


class WaiverBody(BaseModel):
    reason: str = Field(min_length=1, max_length=4000)


class WaiverTransitionBody(BaseModel):
    state: str
    note: str = Field(default="", max_length=4000)


class ReviewSignatureBody(BaseModel):
    credential_id: uuid.UUID


# --------------------------------------------------------------------------- #
# orgs — the tenant anchor every project/job route requires
# --------------------------------------------------------------------------- #
def _org_self_provision_allowed() -> bool:
    # Fail closed unless self-provisioning or a named non-production runtime is explicit.
    return (os.environ.get("LEAF_ORG_SELF_PROVISION") == "1"
            or os.environ.get("LEAF_RUNTIME_ENV") in {"staging", "development", "test", "local"})


# DEV POSTURE (open endpoint) vs LIVE AUTH (F6): POST /api/orgs mints an org.
# With auth OFF (demo) it is UNGATED so the demo can bootstrap the first org_id
# (chicken/egg: you cannot present an org you do not yet have). With
# LEAF_AUTH_LIVE=1 it is GATED behind require_auth_when_live — org creation
# becomes a side effect of a real, verified login and an UNAUTHENTICATED call is
# rejected (401); a client-supplied identity is never trusted. Documented in
# platform/README.md. GET /api/orgs/{org_id} keeps the same 404-not-403
# isolation posture as the project/job reads: a caller may only read THEIR OWN
# org, and a cross-org (or unknown) org yields 404. In live-auth mode the caller
# org is the VERIFIED session's org (deps.get_org_id), never the X-Org-Id header.
# Live auth is invite-only for unbound verified subjects unless explicitly enabled
# by LEAF_ORG_SELF_PROVISION=1 or LEAF_RUNTIME_ENV=staging/development/test/local.
# Existing active bindings remain authoritative; client identity hints are refused.
# Unbound org claims require a handoff unless absent, null, or a blank string.
# Auth-off demo bootstrap stays open. Tiers are always server-derived.
@router.post("/orgs")
def create_org(body: CreateOrgBody, _auth: Any = Depends(require_auth_when_live)):
    if body.tier is not None:
        raise HTTPException(status_code=422, detail="tier is server-derived; clients never set it")
    if _auth is not None:
        # Live auth: identity comes from the VERIFIED token only. A body-supplied
        # subject is refused loudly rather than silently ignored, so a miswired
        # caller learns immediately that client identity hints carry no weight.
        if body.external_subject is not None:
            raise HTTPException(status_code=422,
                                detail="external_subject is a dev-posture seam; "
                                       "live auth binds the verified token subject")
        subject = _auth.get("sub")
        if not subject:
            raise HTTPException(status_code=403, detail="verified token has no external subject")
        binding = store.resolve_active_identity_binding("auth0", str(subject))
        org_claim = _auth.get(platform_deps._server_auth().claim_ns() + "org_id")
        if binding is None and org_claim is not None and (
            not isinstance(org_claim, str) or org_claim.strip()
        ):
            raise HTTPException(
                status_code=409,
                detail="This identity requires authorized workspace provisioning. "
                       "Contact your workspace administrator to complete provisioning, "
                       "then sign in again.",
            )
        if binding is None and not _org_self_provision_allowed():
            raise HTTPException(status_code=403, detail="invite_only")
        try:
            # Self-provisioned orgs start on the Free plan's tier until tier-sync moves them.
            org, created = store.ensure_org_with_identity(
                body.name, "auth0", str(subject),
                tier="hosted_free",
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
    elif body.external_subject is not None:
        # DEV SEAM: bootstrap org + binding in one call, mirroring the live-auth
        # shape, so the billing org-resolve path is exercisable without Auth0.
        try:
            # Self-provisioned orgs start on the Free plan's tier until tier-sync moves them.
            org = store.create_org_with_identity(
                body.name, body.external_authority, body.external_subject,
                tier="hosted_free",
            )
            created = True
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
    else:
        org = store.create_org(body.name)
        created = True
    if created:
        _emit_org_event("org.created", str(org.org_id), {"tier": org.tier})
    return {"org": org.to_dict(), "created": created}


@router.get("/orgs/{org_id}")
def get_org(org_id: uuid.UUID, caller_org: uuid.UUID = Depends(get_org_id)):
    # 404-not-403: a caller may only read its own org; a mismatch leaks nothing.
    if org_id != caller_org:
        raise HTTPException(status_code=404, detail="org not found")
    # Org-scoped by construction: org_id == the caller's verified org.
    org = store.get_org(org_id)
    if org is None:
        raise HTTPException(status_code=404, detail="org not found")
    return {"org": org.to_dict()}


@router.get("/orgs/{org_id}/identities")
def get_org_identities(org_id: uuid.UUID, caller_org: uuid.UUID = Depends(get_org_id)):
    # Match get_org's verified scope and non-disclosing mismatch response.
    if org_id != caller_org or store.get_org(org_id) is None:
        raise HTTPException(status_code=404, detail="org not found")
    return {"identities": project_lifecycle.list_org_identities(org_id)}


def _invitation_response(operation):
    try:
        return operation()
    except org_invitations.InvitationUnavailable:
        raise HTTPException(404, "invitation_unavailable") from None
    except org_invitations.InvitationForbidden:
        raise HTTPException(403, "owner role required") from None
    except org_invitations.InvitationConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError:
        raise HTTPException(400, "invalid invitation token") from None


def _invitation_scope(org_id, actor):
    if org_id != actor.org_id or store.get_org(org_id) is None:
        raise HTTPException(404, "org not found")


async def _invitation_body(request, model):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 1024:
            raise HTTPException(413, "invitation request is too large")
        raw.extend(chunk)
    try:
        return model.model_validate_json(bytes(raw))
    except ValidationError:
        raise HTTPException(422, "invalid invitation request") from None


@router.post("/orgs/{org_id}/invitations", status_code=201)
async def create_org_invitation(org_id: uuid.UUID, request: Request,
                                actor=Depends(platform_deps.get_write_actor)):
    await run_in_threadpool(_invitation_scope, org_id, actor)
    body = await _invitation_body(request, CreateOrgInvitationBody)
    result = await run_in_threadpool(_invitation_response, lambda: org_invitations.create(
        org_id, actor.binding_id, body.label))
    return JSONResponse(result, status_code=201, headers={"Cache-Control": "no-store"})


@router.get("/orgs/{org_id}/invitations")
def list_org_invitations(org_id: uuid.UUID, actor=Depends(platform_deps.get_write_actor)):
    _invitation_scope(org_id, actor)
    return {"invitations": _invitation_response(lambda: org_invitations.list_pending(
        org_id, actor.binding_id))}


@router.delete("/orgs/{org_id}/invitations/{invitation_id}", status_code=204)
def revoke_org_invitation(org_id: uuid.UUID, invitation_id: uuid.UUID,
                          actor=Depends(platform_deps.get_write_actor)):
    _invitation_scope(org_id, actor)
    _invitation_response(lambda: org_invitations.revoke(org_id, actor.binding_id, invitation_id))
    return Response(status_code=204)


@router.post("/invitations/accept")
async def accept_org_invitation(request: Request,
                                identity=Depends(platform_deps.get_verified_external_identity)):
    body = await _invitation_body(request, AcceptOrgInvitationBody)
    result = await run_in_threadpool(_invitation_response, lambda: org_invitations.accept(
        body.token, *identity))
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.get("/orgs/{org_id}/addons")
def get_org_addons(org_id: uuid.UUID, caller_org: uuid.UUID = Depends(get_org_id)):
    if org_id != caller_org or store.get_org(org_id) is None:
        raise HTTPException(status_code=404, detail="org not found")
    with db.connection() as conn:
        settings = tenant_cost_store.get_addon_settings(conn, org_id)
    return {"schema": "leaf.addons.v1", "reader_version": 1, "addons": {
        addon: {**setting, "min_reader_version": 1} for addon, setting in settings.items()}}


@router.put("/orgs/{org_id}/addons/{addon}")
def put_org_addon(org_id: uuid.UUID, addon: str, body: SetAddonModeBody,
                  caller_org: uuid.UUID = Depends(platform_deps.get_owner_write_org_id),
                  _auth: Any = Depends(require_auth_when_live)):
    if org_id != caller_org or store.get_org(org_id) is None:
        raise HTTPException(status_code=404, detail="org not found")
    if addon not in tenant_cost_store.ADDONS:
        raise HTTPException(status_code=404, detail="addon not found")
    # Auth-off is the existing development seam; live audit uses only the
    # verified token subject, never a body field or credential lookup.
    actor = "dev"
    if platform_deps.auth_live():
        if not _auth or not _auth.get("sub"):
            raise HTTPException(status_code=403, detail="verified token has no external subject")
        actor = str(_auth["sub"])
    try:
        setting = tenant_cost_store.validate_addon_mode(
            org_id, addon, body.mode, byo_ref=body.byo_ref, actor=actor)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    with db.connection() as conn:
        tenant_cost_store.set_addon_mode(conn, **setting)
    return {"mode": setting["mode"], "byo_ref": setting["byo_ref"]}


# --------------------------------------------------------------------------- #
# projects
# --------------------------------------------------------------------------- #
class _LifecycleActor(NamedTuple):
    org_id: uuid.UUID
    binding_id: uuid.UUID


def _get_lifecycle_actor(
    x_org_id: str | None = Header(default=None),
    x_actor_binding_id: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> _LifecycleActor:
    """Resolve any active actor; project_lifecycle enforces the project role.

    The existing write dependency intentionally permits only tenant-level
    owners/editors.  Lifecycle membership is narrower: an invited project
    editor may write only that project and a reviewer/read-only member may read
    it.  Live identity still comes only from the verified Auth0 subject.
    """
    if platform_deps.auth_live():
        binding = platform_deps._verified_identity(authorization)
        return _LifecycleActor(
            binding.platform_tenant_id, binding.binding_id,
        )
    if not x_org_id:
        raise HTTPException(status_code=400, detail="missing X-Org-Id")
    try:
        org_id = uuid.UUID(x_org_id)
    except (ValueError, AttributeError):
        raise HTTPException(status_code=400, detail="invalid X-Org-Id") from None
    if not x_actor_binding_id:
        raise HTTPException(status_code=400, detail="missing X-Actor-Binding-Id")
    try:
        binding_id = uuid.UUID(x_actor_binding_id)
    except (ValueError, AttributeError):
        raise HTTPException(status_code=400, detail="invalid X-Actor-Binding-Id") from None
    return _LifecycleActor(org_id, binding_id)


def _lifecycle_response(operation):
    try:
        return operation()
    except project_lifecycle.LifecycleUnavailable:
        raise HTTPException(status_code=404, detail="project resource not found") from None
    except project_lifecycle.LifecycleForbidden:
        raise HTTPException(status_code=403, detail="project access denied") from None
    except project_lifecycle.LifecycleConflict as exc:
        if str(exc) == "archive the project before deleting it":
            return JSONResponse(status_code=409, content={
                "detail": str(exc), "code": "project_not_archived",
            })
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


class SaveProjectPageBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: int = Field(strict=True, ge=0, lt=2147483647)
    # The page validator owns the closed schema, including optional portfolio design fields.
    document: Dict[str, Any]


def _native_response(operation):
    import native_preview_remote as remote
    try:
        return operation()
    except remote.ProtocolError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from None
    except project_lifecycle.LifecycleUnavailable:
        raise HTTPException(status_code=404, detail='Native preview not found.') from None
    except project_lifecycle.LifecycleForbidden:
        raise HTTPException(status_code=403, detail='Project access denied.') from None
    except project_lifecycle.LifecycleConflict:
        raise HTTPException(status_code=409, detail='Native preview conflicts with current project state.') from None
    except ValueError:
        raise HTTPException(status_code=422, detail='Invalid native preview request.') from None
    except Exception:
        raise HTTPException(status_code=503, detail='Native preview storage is unavailable.') from None


async def _native_body(request, limit):
    import native_preview_remote as remote
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > limit:
            raise HTTPException(status_code=413, detail='Native preview request is too large.')
        raw.extend(chunk)
    return _native_response(lambda: remote.parse(bytes(raw)))


@router.post('/projects/{project_id}/native-previews')
async def submit_native_preview(project_id: uuid.UUID, request: Request,
                                idempotency_key: str = Header(alias='Idempotency-Key'),
                                actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    import native_preview_remote as remote
    body = await _native_body(request, 1024)
    result = await run_in_threadpool(_native_response, lambda: remote.submit(
        str(actor.org_id), str(project_id), str(actor.binding_id), body, idempotency_key))
    return JSONResponse(result, status_code=202, headers={'Cache-Control': 'private, no-store'})


# Worker literals precede the dynamic job route. Identity always uses the same
# verified lifecycle dependency as project writes, including in live Auth0 mode.
@router.post('/projects/{project_id}/native-previews/worker/claim')
async def claim_native_preview(project_id: uuid.UUID, request: Request,
                               actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    import native_preview_remote as remote
    body = await _native_body(request, 1024)
    result = await run_in_threadpool(_native_response, lambda: remote.claim(
        str(actor.org_id), str(project_id), str(actor.binding_id), body))
    return JSONResponse(result, headers={'Cache-Control': 'private, no-store'})


@router.get('/projects/{project_id}/native-previews/worker/{job_id}/source')
def native_preview_source(project_id: uuid.UUID, job_id: uuid.UUID,
                          lease_owner: uuid.UUID = Query(), attempt: int = Query(ge=1, le=2147483647),
                          actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    import native_preview_remote as remote
    raw = _native_response(lambda: remote.source_bytes(str(actor.org_id), str(project_id),
        str(actor.binding_id), str(job_id), {'lease_owner': str(lease_owner), 'attempt': attempt}))
    return Response(raw, media_type='application/zip', headers={
        'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})


@router.post('/projects/{project_id}/native-previews/worker/{job_id}/heartbeat')
async def heartbeat_native_preview(project_id: uuid.UUID, job_id: uuid.UUID, request: Request,
                                   actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    import native_preview_remote as remote
    body = await _native_body(request, 1024)
    result = await run_in_threadpool(_native_response, lambda: remote.heartbeat(
        str(actor.org_id), str(project_id), str(actor.binding_id), str(job_id), body))
    return JSONResponse(result, headers={'Cache-Control': 'private, no-store'})


@router.post('/projects/{project_id}/native-previews/worker/{job_id}/complete')
async def complete_native_preview(project_id: uuid.UUID, job_id: uuid.UUID, request: Request,
                                  actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    import native_preview_remote as remote
    body = await _native_body(request, remote.MAX_ENVELOPE)
    result = await run_in_threadpool(_native_response, lambda: remote.complete(
        str(actor.org_id), str(project_id), str(actor.binding_id), str(job_id), body))
    return JSONResponse(result, headers={'Cache-Control': 'private, no-store'})


@router.get('/projects/{project_id}/native-previews/{job_id}')
def get_native_preview(project_id: uuid.UUID, job_id: uuid.UUID,
                       actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    import native_preview_remote as remote
    result = _native_response(lambda: remote.status(
        str(actor.org_id), str(project_id), str(actor.binding_id), str(job_id)))
    return JSONResponse(result, headers={'Cache-Control': 'private, no-store'})


@router.get('/projects/{project_id}/native-previews/{job_id}/screenshot')
def get_native_preview_screenshot(project_id: uuid.UUID, job_id: uuid.UUID,
                                  actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    import native_preview_remote as remote
    raw = _native_response(lambda: remote.screenshot(
        str(actor.org_id), str(project_id), str(actor.binding_id), str(job_id)))
    return Response(raw, media_type='image/png', headers={
        'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})


@router.get('/projects/{project_id}/page')
def get_project_page(project_id: uuid.UUID, actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    from . import project_web_page
    page = _lifecycle_response(lambda: project_web_page.read(actor.org_id, project_id, actor.binding_id))
    return JSONResponse({'page': page}, headers={'Cache-Control': 'private, no-store'})


@router.put('/projects/{project_id}/page')
async def save_project_page(project_id: uuid.UUID, request: Request,
                           actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    from . import project_web_page
    # Bound the raw envelope before parsing, allowing escaped Unicode.
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 2 * 1024 * 1024:
            raise HTTPException(status_code=413, detail='The page document is too large.')
        raw.extend(chunk)
    try:
        body = SaveProjectPageBody.model_validate_json(bytes(raw))
    except ValidationError:
        raise HTTPException(status_code=422, detail='Invalid page document.') from None
    page = await run_in_threadpool(_lifecycle_response, lambda: project_web_page.save(
        actor.org_id, project_id, actor.binding_id, expected_revision=body.expected_revision, document=body.document))
    return JSONResponse({'page': page}, headers={'Cache-Control': 'private, no-store'})


def _proposal_response(operation):
    from . import project_page_proposal as proposals
    headers = {'Cache-Control': 'private, no-store'}
    try:
        return operation()
    except proposals.ProposalError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=headers) from None
    except project_lifecycle.LifecycleUnavailable:
        raise HTTPException(status_code=404, detail='project resource not found', headers=headers) from None
    except project_lifecycle.LifecycleForbidden:
        raise HTTPException(status_code=403, detail='project access denied', headers=headers) from None
    except project_lifecycle.LifecycleConflict:
        raise HTTPException(status_code=409, detail='Portfolio proposal source changed.', headers=headers) from None
    except ValueError:
        raise HTTPException(status_code=422, detail='Invalid portfolio proposal request.', headers=headers) from None


def _get_proposal_actor(
    x_org_id: str | None = Header(default=None),
    x_actor_binding_id: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> _LifecycleActor:
    try:
        return _get_lifecycle_actor(x_org_id, x_actor_binding_id, authorization)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), 'Cache-Control': 'private, no-store'}
        raise


@router.post('/projects/{project_id}/page/proposals')
async def propose_project_page(project_id: str, request: Request,
                               actor: _LifecycleActor = Depends(_get_proposal_actor)):
    from . import project_page_proposal as proposals
    try:
        project_id = uuid.UUID(project_id)
    except ValueError:
        raise HTTPException(status_code=422, detail='Invalid portfolio proposal request.',
                            headers={'Cache-Control': 'private, no-store'}) from None
    # Authorize before consuming even a byte of caller input or spending on a model.
    await run_in_threadpool(_proposal_response, lambda: project_lifecycle.require_project_role(
        actor.org_id, project_id, actor.binding_id, write=True))
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > proposals.MAX_INPUT_BYTES:
            raise HTTPException(status_code=413, detail='Portfolio proposal request is too large.',
                                headers={'Cache-Control': 'private, no-store'})
        raw.extend(chunk)
    body = _proposal_response(lambda: proposals.parse_request(bytes(raw)))
    result = await run_in_threadpool(_proposal_response, lambda: proposals.propose(
        actor.org_id, project_id, actor.binding_id, **body))
    return JSONResponse(result, headers={'Cache-Control': 'private, no-store'})


@router.get('/projects/{project_id}/page/source')
def export_project_page(project_id: uuid.UUID, revision: int = Query(ge=1, le=2147483647),
                        target: Literal['web', 'ios'] = Query(default='web'),
                        actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    from . import project_web_page
    page, archive = _material_response(lambda: project_web_page.export_source(
        actor.org_id, project_id, actor.binding_id, revision=revision, target=target))
    return Response(archive, media_type='application/zip', headers={
        'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
        'Content-Disposition': f'attachment; filename="{target}-page-revision-{revision}.zip"',
        'X-Page-Revision': str(revision), 'X-Page-Digest': page['digest'],
    })


def _material_response(operation):
    import project_material_images as images
    try:
        return _lifecycle_response(operation)
    except images.MaterialStoreUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@router.post('/projects/{project_id}/materials/images', status_code=201)
async def import_project_image(
    project_id: uuid.UUID, request: Request,
    filename: str = Query(min_length=1, max_length=255),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    import project_material_images as images
    # A raw Request, rather than File/Body, keeps authorization before all body
    # reads, including requests without Content-Length.
    await run_in_threadpool(_lifecycle_response, lambda: project_lifecycle.require_project_role(
        actor.org_id, project_id, actor.binding_id, write=True))
    _lifecycle_response(lambda: images.display_name(filename))
    length = request.headers.get('content-length')
    if length is not None:
        try:
            count = int(length)
            if count < 0:
                raise ValueError()
        except ValueError:
            raise HTTPException(status_code=400, detail='invalid Content-Length') from None
        if count > images.MAX_BYTES:
            raise HTTPException(status_code=413, detail='Photo exceeds the 16 MiB limit.')
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > images.MAX_BYTES:
            raise HTTPException(status_code=413, detail='Photo exceeds the 16 MiB limit.')
        data.extend(chunk)
    prepared = await run_in_threadpool(_material_response, lambda: images.prepare_and_store(
        actor.org_id, project_id, filename, bytes(data)))
    material = await run_in_threadpool(_lifecycle_response, lambda: project_materials.commit(
        actor.org_id, project_id, actor.binding_id, prepared))
    return JSONResponse({'material': material}, status_code=201, headers={'Cache-Control': 'private, no-store'})


@router.get('/projects/{project_id}/materials')
def list_project_materials(
    project_id: uuid.UUID, cursor: uuid.UUID | None = None,
    limit: int = Query(default=200, ge=1, le=200),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    result = _lifecycle_response(lambda: project_materials.list_materials(
        actor.org_id, project_id, actor.binding_id, cursor=cursor, limit=limit))
    return JSONResponse(result, headers={'Cache-Control': 'private, no-store'})


@router.get('/projects/{project_id}/materials/{material_id}/content')
def get_project_material_content(
    project_id: uuid.UUID, material_id: uuid.UUID,
    variant: Literal['preview', 'original'] = 'preview',
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    from urllib.parse import quote
    import project_material_images as images
    material = _lifecycle_response(lambda: project_materials.get_material(
        actor.org_id, project_id, actor.binding_id, material_id))
    raw = _material_response(lambda: images.read_content(actor.org_id, project_id, material, variant))
    _lifecycle_response(lambda: project_lifecycle.require_project_role(
        actor.org_id, project_id, actor.binding_id, write=False))
    name = material['name'] if variant == 'original' else 'preview.jpg'
    disposition = 'attachment' if variant == 'original' else 'inline'
    return Response(raw, media_type=material['media_type'] if variant == 'original' else 'image/jpeg', headers={
        'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
        'Content-Disposition': f'{disposition}; filename="photo"; filename*=UTF-8\'\'{quote(name, safe="")}',
    })


def _reference_response(operation):
    import project_reference_materials as originals
    try:
        return _lifecycle_response(operation)
    except originals.ReferenceStoreUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc),
                            headers={'Cache-Control': 'private, no-store'}) from None


@router.post('/projects/{project_id}/reference-files', status_code=201)
async def import_project_reference(
    project_id: uuid.UUID, request: Request,
    filename: str = Query(min_length=1, max_length=255),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    import project_reference_materials as originals
    from . import project_reference_materials as references
    # Keep a raw Request: membership must be checked before any body read.
    await run_in_threadpool(_lifecycle_response, lambda: project_lifecycle.require_project_role(
        actor.org_id, project_id, actor.binding_id, write=True))
    content_type = request.headers.get('content-type', '')
    name, _, maximum = _reference_response(lambda: originals.upload_policy(filename, content_type))
    length = request.headers.get('content-length')
    count = None
    if length is not None:
        if not length or not length.isascii() or not length.isdecimal() or len(length) > 20:
            raise HTTPException(status_code=400, detail='Invalid Content-Length.')
        count = int(length)
        if count > maximum:
            raise HTTPException(status_code=413, detail='Reference exceeds its size limit (MOV 64 MiB; TXT/JSON 8 MiB).')
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > maximum:
            raise HTTPException(status_code=413, detail='Reference exceeds its size limit (MOV 64 MiB; TXT/JSON 8 MiB).')
        if count is not None and len(data) + len(chunk) > count:
            raise HTTPException(status_code=400, detail='Body does not match Content-Length.')
        data.extend(chunk)
    if count is not None and count != len(data):
        raise HTTPException(status_code=400, detail='Body does not match Content-Length.')
    prepared = await run_in_threadpool(_reference_response, lambda: originals.prepare_and_store(
        actor.org_id, project_id, name, content_type, bytes(data)))
    try:
        material = await run_in_threadpool(_lifecycle_response, lambda: references.commit(
            actor.org_id, project_id, actor.binding_id, prepared))
    except HTTPException:
        raise
    except Exception:
        LOGGER.warning('reference_metadata_commit_unavailable')
        raise HTTPException(status_code=503, detail='Original stored, but attachment could not be confirmed. Retry this file safely.',
                            headers={'Cache-Control': 'private, no-store'}) from None
    return JSONResponse({'material': material}, status_code=201, headers={'Cache-Control': 'private, no-store'})


@router.get('/projects/{project_id}/reference-files')
def list_project_references(
    project_id: uuid.UUID, cursor: uuid.UUID | None = None,
    limit: int = Query(default=200, ge=1, le=200),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    from . import project_reference_materials as references
    result = _lifecycle_response(lambda: references.list_materials(
        actor.org_id, project_id, actor.binding_id, cursor=cursor, limit=limit))
    return JSONResponse(result, headers={'Cache-Control': 'private, no-store'})


@router.get('/projects/{project_id}/reference-files/{material_id}/content')
def get_project_reference_content(
    project_id: uuid.UUID, material_id: uuid.UUID,
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    from urllib.parse import quote
    import project_reference_materials as originals
    from . import project_reference_materials as references
    material = _lifecycle_response(lambda: references.get_material(
        actor.org_id, project_id, actor.binding_id, material_id))
    raw = _reference_response(lambda: originals.read_content(actor.org_id, project_id, material))
    _lifecycle_response(lambda: project_lifecycle.require_project_role(
        actor.org_id, project_id, actor.binding_id, write=False))
    return Response(raw, media_type=material['media_type'], headers={
        'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
        'Content-Disposition': f'attachment; filename="reference"; filename*=UTF-8\'\'{quote(material["name"], safe="")}',
        'X-Content-SHA256': material['sha256'],
    })


@router.put("/orgs/{org_id}/identities/{binding_id}/label")
def set_identity_display_name(
    org_id: uuid.UUID, binding_id: uuid.UUID, body: SetIdentityDisplayNameBody,
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    if org_id != actor.org_id:
        raise HTTPException(status_code=404, detail="org not found")
    try:
        identity = project_lifecycle.set_identity_display_name(
            org_id, actor.binding_id, binding_id, body.display_name,
        )
    except project_lifecycle.LifecycleForbidden:
        raise HTTPException(
            status_code=403, detail="only the organization owner can name members",
        ) from None
    except project_lifecycle.LifecycleUnavailable:
        raise HTTPException(status_code=404, detail="identity not found") from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"identity": identity}


@router.post("/projects")
def create_project(
    body: CreateProjectBody,
    actor: platform_deps.WriteActor = Depends(platform_deps.get_write_actor),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    # This route is the canonical platform project factory. Authority remains a
    # server policy and cannot be selected by request headers or body fields.
    #
    # The creator's project membership is written WITH the project row. Project
    # lifecycle authority is membership-only (project_lifecycle
    # ._require_project_role), so a project created here without it could never
    # be deleted, exported, or shared by ANYONE, its creator included -- observed
    # live on staging 2026-08-24 as POST /api/projects 200 followed by DELETE
    # /api/projects/{id} 403 for the same verified subject. The auth-off dev seam
    # proves no identity, so it stays as it was unless the caller opts in by
    # sending X-Actor-Binding-Id.
    if idempotency_key is not None:
        if actor.binding_id is None:
            raise HTTPException(status_code=400, detail="missing X-Actor-Binding-Id")
        return _lifecycle_response(lambda: project_lifecycle.create_canonical_project(
            actor.org_id, actor.binding_id, name=body.name, idempotency_key=idempotency_key,
        ))
    try:
        project, created = store.get_or_create_project(
            actor.org_id,
            body.name,
            authority_mode="postgres_canonical",
            creator_binding_id=actor.binding_id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"project": project.to_dict(), "created": created}


@router.post("/projects/from-template")
def create_project_from_template(
    body: CreateFromTemplateBody,
    actor: platform_deps.WriteActor = Depends(platform_deps.get_write_actor),
    idempotency_key: str = Header(alias="Idempotency-Key"),
):
    from . import example_templates

    if actor.binding_id is None:
        raise HTTPException(status_code=400, detail="missing X-Actor-Binding-Id")
    bundle = example_templates.get(body.template_id)
    if bundle is None:
        raise HTTPException(status_code=404, detail="template not found")
    import write_loop

    if write_loop.drawing_mutations_refusal() is not None:
        raise HTTPException(status_code=503, detail="drawing mutations temporarily unavailable")
    return _lifecycle_response(lambda: project_lifecycle.create_canonical_project(
        actor.org_id, actor.binding_id, name=bundle["name"], idempotency_key=idempotency_key,
        template=bundle,
    ))


@router.post("/projects/{project_id}/arlo-examples/{example_id}/inputs", status_code=201)
def register_arlo_example(project_id: uuid.UUID, example_id: str, body: RegisterArloExampleBody,
                          idempotency_key: str = Header(alias="Idempotency-Key"),
                          actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    return _lifecycle_response(lambda: arlo_lab.register_input(
        actor.org_id, project_id, actor.binding_id, example_id=example_id,
        example_version=body.example_version, idempotency_key=idempotency_key))


@router.post("/projects/{project_id}/reference-files/{material_id}/arlo-input", status_code=201)
def register_arlo_reference(project_id: uuid.UUID, material_id: uuid.UUID,
                            idempotency_key: str = Header(alias="Idempotency-Key"),
                            actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    result = _reference_response(lambda: arlo_lab.register_reference_input(
        actor.org_id, project_id, actor.binding_id, material_id=material_id,
        idempotency_key=idempotency_key))
    return JSONResponse(result, status_code=201, headers={"Cache-Control": "private, no-store"})


@router.get("/projects/{project_id}/arlo-inputs/{input_version_id}")
def get_arlo_input(project_id: uuid.UUID, input_version_id: uuid.UUID,
                   actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    result = _lifecycle_response(lambda: arlo_lab.read_input(
        actor.org_id, project_id, actor.binding_id, input_version_id))
    return JSONResponse(result, headers={"Cache-Control": "private, no-store"})


@router.post("/projects/{project_id}/arlo-inputs/{input_version_id}/revisions", status_code=201)
def revise_arlo_input(project_id: uuid.UUID, input_version_id: uuid.UUID, body: ReviseArloInputBody,
                      idempotency_key: str = Header(alias="Idempotency-Key"),
                      actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    result = _lifecycle_response(lambda: arlo_lab.revise_input(
        actor.org_id, project_id, actor.binding_id, input_version_id,
        patch=body.patch, idempotency_key=idempotency_key))
    return JSONResponse(result, status_code=201, headers={"Cache-Control": "private, no-store"})


@router.post("/projects/{project_id}/arlo-inputs/{input_version_id}/restore")
def restore_arlo_input(project_id: uuid.UUID, input_version_id: uuid.UUID,
                       idempotency_key: str = Header(alias="Idempotency-Key"),
                       actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    result = _lifecycle_response(lambda: arlo_lab.revise_input(
        actor.org_id, project_id, actor.binding_id, input_version_id,
        restore=True, idempotency_key=idempotency_key))
    return JSONResponse(result, headers={"Cache-Control": "private, no-store"})


class ActivateRetainedArloInputBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_version_id: uuid.UUID


@router.post("/projects/{project_id}/arlo-inputs/{original_id}/activate")
def activate_retained_arlo_input(project_id: uuid.UUID, original_id: uuid.UUID,
                                 body: ActivateRetainedArloInputBody,
                                 actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    result = _lifecycle_response(lambda: arlo_lab.activate_retained_input(
        actor.org_id, project_id, actor.binding_id, original_id, body.input_version_id))
    return JSONResponse(result, headers={"Cache-Control": "private, no-store"})


@router.get("/projects/{project_id}/arlo-jobs/{job_id}")
def get_arlo_job(project_id: uuid.UUID, job_id: uuid.UUID,
                 input_diagnostics: bool = False,
                 actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    result = _lifecycle_response(lambda: arlo_lab.job_view(
        actor.org_id, project_id, actor.binding_id, job_id, input_diagnostics=input_diagnostics))
    if input_diagnostics:
        return JSONResponse(result, headers={"Cache-Control": "private, no-store"})
    return result


@router.post("/projects/{project_id}/arlo-jobs/{job_id}/cancel")
def cancel_arlo_job(project_id: uuid.UUID, job_id: uuid.UUID,
                    actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    return _lifecycle_response(lambda: arlo_lab.job_view(
        actor.org_id, project_id, actor.binding_id, job_id, cancel=True))


@router.get("/projects/{project_id}/arlo-jobs/{job_id}/reviews")
def get_arlo_reviews(project_id: uuid.UUID, job_id: uuid.UUID,
                     actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    return _lifecycle_response(lambda: arlo_review.reviews(actor.org_id,project_id,actor.binding_id,job_id))


@router.post("/projects/{project_id}/arlo-jobs/{job_id}/reviews", status_code=201)
def review_arlo_proposal(project_id: uuid.UUID, job_id: uuid.UUID, body: arlo_review.ReviewDecision,
                         idempotency_key: str = Header(alias="Idempotency-Key"),
                         actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    return _lifecycle_response(lambda: arlo_review.review(actor.org_id,project_id,actor.binding_id,job_id,body,idempotency_key))


@router.post("/projects/blank", status_code=201)
def create_blank_project(
    body: CreateBlankProjectBody,
    idempotency_key: str = Header(alias="Idempotency-Key"),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    return _lifecycle_response(lambda: project_lifecycle.create_blank_project(
        actor.org_id, actor.binding_id, name=body.name, idempotency_key=idempotency_key,
    ))


@router.get("/projects")
def list_projects(org_id: uuid.UUID = Depends(get_org_id), archived: bool = False):
    projects = store.list_projects(org_id, archived=True) if archived else store.list_projects(org_id)
    return {"projects": [p if isinstance(p, dict) else p.to_dict() for p in projects]}


@router.get("/projects/{project_id}")
def open_project(project_id: uuid.UUID, org_id: uuid.UUID = Depends(get_org_id)):
    """Workspace hydration payload: project + drawing_versions[] + jobs[] + built_tools[]."""
    payload = store.hydrate_project(org_id, project_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="project not found")
    return payload


@router.get("/projects/{project_id}/lifecycle")
def get_project_lifecycle(
    project_id: uuid.UUID,
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    return _lifecycle_response(lambda: project_lifecycle.project_snapshot(
        actor.org_id, project_id, actor.binding_id,
    ))


def _project_repository_authority(
    project_id: uuid.UUID, actor: _LifecycleActor, *, write: bool,
):
    try:
        project_lifecycle.require_project_role(
            actor.org_id, project_id, actor.binding_id, write=write,
        )
        project = store.get_project(actor.org_id, project_id)
        if project is None or project.status != "active":
            raise project_lifecycle.LifecycleUnavailable()
    except project_lifecycle.LifecycleUnavailable:
        raise HTTPException(status_code=404, detail="project resource not found") from None
    except project_lifecycle.LifecycleForbidden:
        raise HTTPException(status_code=403, detail="project access denied") from None
    except project_lifecycle.LifecycleConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except Exception:
        raise HTTPException(status_code=503, detail="repository authority unavailable") from None

    try:
        operation = (store.ensure_project_repository_authority if write
                     else store.resolve_project_repository_authority)
        authority = operation(actor.org_id, actor.org_id, project_id)
        if authority is None and not write:
            return None
        fields = {"tenant_id", "organization_id", "project_id", "repo_key"}
        if not isinstance(authority, dict) or set(authority) != fields:
            raise ValueError()
        for value in authority.values():
            if not isinstance(value, str) or str(uuid.UUID(value)) != value:
                raise ValueError()
        if (authority["tenant_id"] != str(actor.org_id)
                or authority["organization_id"] != str(actor.org_id)
                or authority["project_id"] != str(project_id)):
            raise ValueError()
        return {"authority": authority}
    except Exception:
        raise HTTPException(status_code=503, detail="repository authority unavailable") from None


@router.get("/projects/{project_id}/repository-authority")
def get_project_repository_authority(
    project_id: uuid.UUID,
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    result = _project_repository_authority(project_id, actor, write=False)
    if result is None:
        raise HTTPException(status_code=404, detail="project resource not found")
    return result


@router.post("/projects/{project_id}/repository-authority")
def ensure_project_repository_authority(
    project_id: uuid.UUID,
    body: EnsureProjectRepositoryAuthorityBody,
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    return _project_repository_authority(project_id, actor, write=True)


@router.post("/projects/{project_id}/members", status_code=201)
def invite_project_member(
    project_id: uuid.UUID,
    body: InviteProjectMemberBody,
    idempotency_key: str = Header(alias="Idempotency-Key"),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    return _lifecycle_response(lambda: project_lifecycle.invite_project_member(
        actor.org_id, project_id, actor.binding_id, member_binding_id=body.binding_id,
        role=body.role, idempotency_key=idempotency_key,
    ))


@router.delete("/projects/{project_id}/members/{membership_id}")
def revoke_project_member(
    project_id: uuid.UUID,
    membership_id: uuid.UUID,
    idempotency_key: str = Header(alias="Idempotency-Key"),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    return _lifecycle_response(lambda: project_lifecycle.revoke_project_member(
        actor.org_id, project_id, actor.binding_id, membership_id=membership_id,
        idempotency_key=idempotency_key,
    ))


@router.get("/projects/{project_id}/files/by-path")
def get_project_file_by_path(
    project_id: uuid.UUID,
    path: str = Query(min_length=1, max_length=512),
    history_file: Optional[uuid.UUID] = None,
    history_revision: Optional[int] = Query(default=None, ge=1, le=2147483647),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    result = _lifecycle_response(lambda: project_lifecycle.get_project_file_by_path(
        actor.org_id, project_id, actor.binding_id, path=path,
        history_file=history_file, history_revision=history_revision,
    ))
    return JSONResponse(result, headers={"Cache-Control": "private, no-store"})


@router.put("/projects/{project_id}/files")
def put_project_file(
    project_id: uuid.UUID,
    body: PutProjectFileBody,
    idempotency_key: str = Header(alias="Idempotency-Key"),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    return _lifecycle_response(lambda: project_lifecycle.put_project_file(
        actor.org_id, project_id, actor.binding_id, path=body.path,
        media_type=body.media_type, content=body.content,
        idempotency_key=idempotency_key, expected_revision=body.expected_revision,
        expected_file_id=body.expected_file_id,
    ))


@router.delete("/projects/{project_id}/files/{file_id}")
def delete_project_file(
    project_id: uuid.UUID,
    file_id: uuid.UUID,
    idempotency_key: str = Header(alias="Idempotency-Key"),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    return _lifecycle_response(lambda: project_lifecycle.delete_project_file(
        actor.org_id, project_id, actor.binding_id, file_id=file_id,
        idempotency_key=idempotency_key,
    ))


@router.post("/projects/{project_id}/clone", status_code=201)
def clone_project(
    project_id: uuid.UUID,
    body: CloneProjectBody,
    idempotency_key: str = Header(alias="Idempotency-Key"),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    return _lifecycle_response(lambda: project_lifecycle.clone_project(
        actor.org_id, project_id, actor.binding_id, name=body.name,
        idempotency_key=idempotency_key,
    ))


@router.post("/projects/{project_id}/export")
def export_project(
    project_id: uuid.UUID,
    idempotency_key: str = Header(alias="Idempotency-Key"),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    return _lifecycle_response(lambda: project_lifecycle.export_project(
        actor.org_id, project_id, actor.binding_id, idempotency_key=idempotency_key,
    ))


def _require_account_export(response: Response) -> None:
    if not org_export.account_export_enabled():
        raise HTTPException(404, "Not Found")
    response.headers["Cache-Control"] = "private, no-store"


@router.post("/studio/account/export", status_code=202, dependencies=[Depends(_require_account_export)])
def request_account_export(
    background: BackgroundTasks,
    idempotency_key: str = Header(alias="Idempotency-Key"),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    export_id = _lifecycle_response(lambda: org_export.request_account_export(actor, idempotency_key))
    background.add_task(org_export.run_account_export, export_id)
    return {"export_id": export_id}


@router.get("/studio/account/export/{export_id}", dependencies=[Depends(_require_account_export)])
def account_export_state(export_id: uuid.UUID, actor: _LifecycleActor = Depends(_get_lifecycle_actor)):
    return _lifecycle_response(lambda: org_export.account_export_state(actor, export_id))


@router.post("/orgs/{org_id}/export")
def export_org(
    org_id: uuid.UUID,
    idempotency_key: str = Header(alias="Idempotency-Key"),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    # Composes the per-project export for every org project; bounded, fails
    # closed with 403 on a cross-org actor before any read.
    try:
        return _lifecycle_response(lambda: org_export.export_org(
            org_id, actor, idempotency_key=idempotency_key,
        ))
    except org_export.OrgExportForbidden:
        raise HTTPException(status_code=403, detail="org access denied") from None


@router.post("/projects/{project_id}/rename")
def rename_project(
    project_id: uuid.UUID,
    body: RenameProjectBody,
    idempotency_key: str = Header(alias="Idempotency-Key"),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    return _lifecycle_response(lambda: project_lifecycle.rename_project(
        actor.org_id, project_id, actor.binding_id, name=body.name,
        idempotency_key=idempotency_key,
    ))


@router.post("/projects/{project_id}/reset")
def reset_project(
    project_id: uuid.UUID,
    idempotency_key: str = Header(alias="Idempotency-Key"),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    return _lifecycle_response(lambda: project_lifecycle.reset_project(
        actor.org_id, project_id, actor.binding_id, idempotency_key=idempotency_key,
    ))


@router.post("/projects/{project_id}/archive")
def archive_project(
    project_id: uuid.UUID,
    idempotency_key: str = Header(alias="Idempotency-Key"),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    return _lifecycle_response(lambda: project_lifecycle.archive_project(
        actor.org_id, project_id, actor.binding_id, idempotency_key=idempotency_key,
    ))


@router.post("/projects/{project_id}/restore")
def restore_project(
    project_id: uuid.UUID,
    idempotency_key: str = Header(alias="Idempotency-Key"),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
):
    return _lifecycle_response(lambda: project_lifecycle.restore_project(
        actor.org_id, project_id, actor.binding_id, idempotency_key=idempotency_key,
    ))


class DeleteProjectBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm_name: Optional[str] = Field(default=None, strict=True)


def project_artifact_delete_object(key: str, version_or_sha256: str):
    # Fail closed: key + SHA is inventory, not an atomic delete precondition.
    # A future backend must use supported conditional deletion (version ID or
    # ETag match), or producer-proven immutable unique keys. Otherwise leave the
    # row queued; the current upload backend only exposes delete(key).
    raise RuntimeError("exact-identity artifact deletion backend is not configured")


@router.delete("/projects/{project_id}")
def delete_project(
    project_id: uuid.UUID,
    idempotency_key: str = Header(alias="Idempotency-Key"),
    actor: _LifecycleActor = Depends(_get_lifecycle_actor),
    body: Optional[DeleteProjectBody] = None,
):
    response = _lifecycle_response(lambda: project_lifecycle.delete_project(
        actor.org_id, project_id, actor.binding_id, idempotency_key=idempotency_key,
        confirm_name=body.confirm_name if body is not None else None,
    ))
    try:
        project_lifecycle.sweep_project_artifacts(project_id, project_artifact_delete_object)
    except Exception:
        LOGGER.warning("project artifact sweep deferred project_id=%s", project_id)
    return response


@router.post("/projects/{project_id}/drawing-versions/import", status_code=201)
def import_drawing_version(
    project_id: uuid.UUID,
    body: ImportDrawingVersionBody,
    idempotency_key: str = Header(alias="Idempotency-Key"),
    org_id: uuid.UUID = Depends(get_write_org_id),
    actor_binding_id: uuid.UUID = Depends(get_write_binding_id),
):
    """Adopt a ready same-org account upload using server-derived refs and provenance."""
    # Two independent gates, both fail-closed, checked in this order:
    #   1. the lane's own activation flag (default OFF) — a deployment that has
    #      not explicitly enabled upload/import never writes at all;
    #   2. the shared cutover fence, held across the commit, so a drain started
    #      mid-flight cannot be crossed by this already-admitted request.
    if not upload_import_mutations_enabled():
        raise HTTPException(
            status_code=503,
            detail="drawing upload/import mutations are temporarily disabled",
        )
    # The typed fence guard yields the reason code from its one read, so the
    # 503 names that fence state and the log line carries its code.
    with drawing_mutation_refusal_guard() as refusal:
        if refusal is not None:
            LOGGER.warning("drawing_mutation_refused reason=%s surface=%s",
                           refusal, "platform.import_drawing_version")
            raise HTTPException(
                status_code=503, detail=fence_refusal_message(refusal))
        try:
            version, replayed = store.import_ready_account_upload(
                org_id,
                project_id,
                source_drawing_id=body.source.drawing_id,
                source_version=body.source.version,
                name=body.name,
                idempotency_key=idempotency_key,
                actor_binding_id=actor_binding_id,
            )
        except store.DrawingImportUnavailable as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except store.DrawingImportForbidden as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except store.DrawingImportConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"drawing_version": version.to_dict(), "replayed": replayed}


# --------------------------------------------------------------------------- #
# jobs
# --------------------------------------------------------------------------- #
@router.post("/projects/{project_id}/jobs")
def create_job(project_id: uuid.UUID, body: CreateJobBody,
               org_id: uuid.UUID = Depends(get_write_org_id)):
    if body.kind not in JOB_KINDS:
        raise HTTPException(status_code=422, detail=f"kind must be one of {list(JOB_KINDS)}")
    # ownership check first: 404 (not 403) if the project is not the caller's
    # — kept BEFORE entitlement so a cross-org probe learns nothing new.
    if store.get_project(org_id, project_id) is None:
        raise HTTPException(status_code=404, detail="project not found")
    # Tier-branching entitlement enforcement (P1 floor): the caller org's tier
    # must grant the capability this job kind consumes; fail closed. The org
    # read happens INSIDE the helper's fail-closed boundary (a DB hiccup on the
    # enforcement read refuses with the structured 503, not a bare 500).
    denial = entitlements.stored_job_entitlement_denial(org_id, body.kind)
    if denial is not None:
        return denial
    job = _lifecycle_response(lambda: store.create_job(
        org_id, project_id, body.kind, tool_name=body.tool, params=body.params
    ))
    return {"job": job.to_dict()}


@router.get("/projects/{project_id}/jobs")
def list_jobs(project_id: uuid.UUID, org_id: uuid.UUID = Depends(get_org_id)):
    if store.get_project(org_id, project_id) is None:
        raise HTTPException(status_code=404, detail="project not found")
    return {"jobs": [j.to_dict() for j in store.list_jobs(org_id, project_id)]}


@router.get("/jobs/{job_id}")
def get_job(job_id: uuid.UUID, org_id: uuid.UUID = Depends(get_org_id)):
    job = store.get_job(org_id, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return {"job": job.to_dict()}


# --------------------------------------------------------------------------- #
# built tools (project plugin versions & active pointer)
# --------------------------------------------------------------------------- #
@router.get("/projects/{project_id}/built-tools")
def list_built_tools(project_id: uuid.UUID, org_id: uuid.UUID = Depends(get_org_id)):
    if store.get_project(org_id, project_id) is None:
        raise HTTPException(status_code=404, detail="project not found")
    tools = store.list_built_tools(org_id, project_id)
    active_tool_id = store.get_active_built_tool_id(org_id, project_id)
    return {
        "active_tool_id": str(active_tool_id) if active_tool_id is not None else None,
        "built_tools": [t.to_dict() for t in tools],
    }


@router.post("/projects/{project_id}/built-tools")
def create_built_tool(
    project_id: uuid.UUID,
    body: CreateBuiltToolBody,
    org_id: uuid.UUID = Depends(get_write_org_id),
):
    if store.get_project(org_id, project_id) is None:
        raise HTTPException(status_code=404, detail="project not found")
    tool, created = _lifecycle_response(lambda: store.record_project_built_tool(
        org_id, project_id, body.name, body.manifest,
        version=body.version, source_ref=body.source_ref, provenance=body.provenance,
    ))
    active_tool_id = store.get_active_built_tool_id(org_id, project_id)
    return JSONResponse(
        status_code=201 if created else 200,
        content={
            "active_tool_id": str(active_tool_id) if active_tool_id is not None else str(tool.tool_id),
            "tool": tool.to_dict(),
            "created": created,
        },
    )


@router.post("/projects/{project_id}/built-tools/{tool_id}/activate")
def activate_built_tool(
    project_id: uuid.UUID,
    tool_id: uuid.UUID,
    org_id: uuid.UUID = Depends(get_write_org_id),
):
    if store.get_project(org_id, project_id) is None:
        raise HTTPException(status_code=404, detail="project not found")
    tool = _lifecycle_response(
        lambda: store.activate_built_tool(org_id, project_id, tool_id)
    )
    if tool is None:
        raise HTTPException(status_code=404, detail="built tool not found")
    return {
        "active_tool_id": str(tool.tool_id),
        "tool": tool.to_dict(),
    }


# Canonical records require a server-owned postgres_canonical cutover.  Clients
# cannot select authority mode in a header or body.
@router.post("/projects/{project_id}/history")
def append_history(project_id: uuid.UUID, body: CanonicalRecordBody,
                   idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
                   org_id: uuid.UUID = Depends(get_write_org_id)):
    if store.get_project(org_id, project_id) is None:
        raise HTTPException(status_code=404, detail="project not found")
    try:
        operation = store.append_history_operation(
            org_id, project_id, body.operation_type or "drawing.mutation", body.payload,
            idempotency_key or "", parent_operation_ids=body.parent_operation_ids,
            branch_name=body.branch_name,
        )
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"operation": {"operation_id": str(operation.operation_id),
                           "content_hash": operation.content_hash.to_dict(),
                           "idempotency_key": operation.idempotency_key}}


@router.post("/projects/{project_id}/solves")
def append_solve(project_id: uuid.UUID, body: CanonicalRecordBody,
                 idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
                 org_id: uuid.UUID = Depends(get_write_org_id)):
    raise HTTPException(
        status_code=405,
        detail="canonical solve records are worker-owned; submit a durable solve job",
    )


@router.post("/projects/{project_id}/share-grants", status_code=201)
def create_share_grant(
    project_id: uuid.UUID,
    body: ShareGrantBody,
    org_id: uuid.UUID = Depends(get_write_org_id),
    binding_id: uuid.UUID = Depends(get_write_binding_id),
):
    from . import access
    try:
        grant = access.create_project_share_grant(
            org_id, project_id, binding_id,
            role=body.role, ttl_seconds=body.ttl_seconds)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"grant": grant}


@router.delete("/projects/{project_id}/share-grants/{grant_id}")
def revoke_share_grant(
    project_id: uuid.UUID,
    grant_id: uuid.UUID,
    org_id: uuid.UUID = Depends(get_write_org_id),
    binding_id: uuid.UUID = Depends(get_write_binding_id),
):
    from . import access
    try:
        outcome = access.revoke_project_share_grant(
            org_id, project_id, grant_id, binding_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    if outcome == "missing":
        raise HTTPException(status_code=404, detail="share grant not found")
    return {"grant_id": str(grant_id), "status": "revoked"}


@router.post("/share-grants/resolve")
def resolve_share_grant(body: ShareTokenBody):
    from . import access
    try:
        grant = access.resolve_project_share_token(body.token)
    except ValueError:
        grant = None
    if grant is None:
        # Avoid an oracle across malformed, unknown, expired, and revoked tokens.
        raise HTTPException(status_code=404, detail="share grant not found")
    return {"grant": grant}


@router.get("/snapshots/{snapshot_id}")
def read_snapshot(snapshot_id: uuid.UUID, _org_id: uuid.UUID = Depends(get_org_id)):
    from . import snapshots
    item = snapshots.get_snapshot(snapshot_id)
    if item is None:
        raise HTTPException(status_code=404, detail="snapshot not found")
    return {"snapshot": item}


@router.post("/snapshots/diff")
def diff_snapshots(body: SnapshotDiffBody, _org_id: uuid.UUID = Depends(get_org_id)):
    from . import snapshots
    left = snapshots.get_snapshot(body.left_snapshot_id)
    right = snapshots.get_snapshot(body.right_snapshot_id)
    if left is None or right is None or left["snapshot_kind"] != right["snapshot_kind"]:
        raise HTTPException(status_code=404, detail="comparable snapshots not found")
    return {"kind": left["snapshot_kind"], "changes": snapshots.diff(left["content"], right["content"])}


@router.post("/projects/{project_id}/solves/{solve_id}/compliance", status_code=201)
def run_compliance(project_id: uuid.UUID, solve_id: uuid.UUID, body: ComplianceRunBody,
                   org_id: uuid.UUID = Depends(get_write_org_id)):
    from . import compliance_store
    try:
        return compliance_store.record_pinned_run(org_id, project_id, solve_id, body.inputs)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.get("/projects/{project_id}/solves/{solve_id}/compliance-findings")
def compliance_findings(project_id: uuid.UUID, solve_id: uuid.UUID,
                        org_id: uuid.UUID = Depends(get_org_id)):
    from . import compliance_store
    return {"findings": compliance_store.list_findings(org_id, project_id, solve_id)}


@router.post("/projects/{project_id}/compliance-findings/{finding_id}/waivers", status_code=201)
def propose_compliance_waiver(project_id: uuid.UUID, finding_id: uuid.UUID, body: WaiverBody,
                              org_id: uuid.UUID = Depends(get_write_org_id),
                              binding_id: uuid.UUID = Depends(get_write_binding_id)):
    from . import compliance_store
    try:
        return compliance_store.propose_waiver(
            org_id, project_id, finding_id, binding_id, body.reason)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.post("/projects/{project_id}/compliance-waivers/{waiver_id}/transitions")
def transition_compliance_waiver(project_id: uuid.UUID, waiver_id: uuid.UUID,
                                 body: WaiverTransitionBody,
                                 org_id: uuid.UUID = Depends(get_write_org_id),
                                 binding_id: uuid.UUID = Depends(get_write_binding_id)):
    from . import compliance_store
    try:
        return compliance_store.transition_waiver(
            org_id, project_id, waiver_id, binding_id, body.state, body.note)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.post("/projects/{project_id}/solves/{solve_id}/evidence-bundles", status_code=201)
def create_evidence_bundle(project_id: uuid.UUID, solve_id: uuid.UUID,
                           idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
                           org_id: uuid.UUID = Depends(get_write_org_id)):
    from . import evidence_store
    try:
        return evidence_store.create_bundle(
            org_id, project_id, solve_id, idempotency_key or "")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.get("/projects/{project_id}/evidence-bundles/{bundle_id}")
def export_evidence_bundle(project_id: uuid.UUID, bundle_id: uuid.UUID,
                           org_id: uuid.UUID = Depends(get_org_id)):
    from . import evidence_store
    bundle = evidence_store.export_bundle(org_id, project_id, bundle_id)
    if bundle is None:
        raise HTTPException(status_code=404, detail="evidence bundle not found")
    return bundle


@router.get("/projects/{project_id}/evidence-bundles")
def list_evidence_bundles(
    project_id: uuid.UUID,
    limit: int = Query(default=20, ge=1, le=100),
    org_id: uuid.UUID = Depends(get_org_id),
):
    from . import evidence_store
    return {"bundles": evidence_store.list_bundles(org_id, project_id, limit=limit)}


@router.get("/professional-review/context")
def get_professional_review_context(
    org_id: uuid.UUID = Depends(get_org_id),
    binding_id: uuid.UUID = Depends(get_review_binding_id),
):
    from . import signing
    return signing.review_context(org_id, binding_id)


@router.post("/projects/{project_id}/evidence-bundles/{bundle_id}/signatures", status_code=201)
def countersign_evidence_bundle(
    project_id: uuid.UUID,
    bundle_id: uuid.UUID,
    body: ReviewSignatureBody,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    org_id: uuid.UUID = Depends(get_org_id),
    binding_id: uuid.UUID = Depends(get_review_binding_id),
):
    from . import signing
    try:
        return signing.countersign(
            org_id, project_id, bundle_id, body.credential_id, binding_id,
            idempotency_key or "")
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.get("/projects/{project_id}/review-signatures/{signature_id}/verify")
def verify_review_signature(project_id: uuid.UUID, signature_id: uuid.UUID,
                            org_id: uuid.UUID = Depends(get_org_id)):
    from . import signing
    result = signing.verify_signature(org_id, project_id, signature_id)
    if result.get("errors") == ["signature_not_found"]:
        raise HTTPException(status_code=404, detail="review signature not found")
    return result


@router.post("/shared/evidence-bundles/{bundle_id}/resolve")
def resolve_shared_evidence_bundle(bundle_id: uuid.UUID, body: ShareTokenBody):
    from . import access, evidence_store
    try:
        grant = access.resolve_project_share_token(body.token)
    except ValueError:
        grant = None
    if grant is None:
        raise HTTPException(status_code=404, detail="shared evidence bundle not found")
    bundle = evidence_store.export_bundle(
        uuid.UUID(grant["org_id"]), uuid.UUID(grant["project_id"]), bundle_id)
    if bundle is None:
        raise HTTPException(status_code=404, detail="shared evidence bundle not found")
    return {"role": grant["role"], **bundle}


# --------------------------------------------------------------------------- #
# offboarding (admin/operator-gated — the only hard-delete path)
# --------------------------------------------------------------------------- #
# Integration seam: a deploy may override these module attributes. The defaults purge
# the EFS drawing store, the tenant git repo and (when enabled) the vault secret, and
# cancel the Stripe subscription; `steps` reports what each one actually did.
key_purge_hook: PurgeHook = default_key_purge_hook
blob_purge_hook: PurgeHook = default_blob_purge_hook
stripe_cancel_hook: StripeCancelHook = default_stripe_cancel_hook


@router.delete("/orgs/{org_id}")
def offboard(org_id: uuid.UUID, x_admin_token: str | None = Header(default=None)):
    admin_token = os.environ.get("PLATFORM_ADMIN_TOKEN")
    if not admin_token:
        # fail closed when the env is unset (no token configured => no offboarding)
        raise HTTPException(status_code=503, detail="offboarding not configured (no admin token)")
    # F16: constant-time compare (hmac.compare_digest) so the admin token cannot be
    # recovered byte-by-byte via response-timing. Guard None first (compare_digest
    # rejects None) and compare as bytes so a non-ASCII header can't raise.
    if x_admin_token is None or not hmac.compare_digest(
        x_admin_token.encode("utf-8"), admin_token.encode("utf-8")
    ):
        raise HTTPException(status_code=403, detail="admin token required")
    try:
        result = offboard_org(
            org_id, key_purge_hook=key_purge_hook, blob_purge_hook=blob_purge_hook,
            stripe_cancel_hook=stripe_cancel_hook,
        )
    except OrgNotFound:
        raise HTTPException(status_code=404, detail="org not found")
    _emit_org_event("org.offboarded", str(result.org_id), {"status": result.status})
    return {
        "org_id": str(result.org_id), "status": result.status,
        "deleted_projects": result.deleted_projects,
        "purged_secret_refs": len(result.secret_refs),
        "purged_blob_refs": len(result.blob_refs),
        # hard-PURGE audit window (migration 0002; DELETION-OFFBOARDING-DESIGN.md sec 3)
        "purge_requested_at": (
            result.purge_requested_at.isoformat() if result.purge_requested_at else None
        ),
        "purge_completed_at": (
            result.purge_completed_at.isoformat() if result.purge_completed_at else None
        ),
        # what the operator may confirm in writing (terms section 9, privacy section 6)
        "steps": result.steps,
        "retained_records": result.retained_records,
    }


# --------------------------------------------------------------------------- #
# billing tier sync (flag-gated skeleton, DARK by default — contract/BILLING.md §3)
# --------------------------------------------------------------------------- #
class BillingTierSyncBody(BaseModel):
    """Subscription facts as leaf_website's Stripe webhook knows them —
    the SAME fields the Post-Login Action reads from app_metadata.leaf, so
    both legs derive the tier from identical inputs. Never carries a
    Claude/Anthropic credential (contract/AUTH.md §0) and never carries a
    literal tier (single derivation path — the mapping table decides)."""
    plan: Optional[str] = None
    subscription_active: Optional[bool] = None
    subscription_status: Optional[str] = None
    stripe_subscription_id: Optional[str] = Field(default=None, max_length=255)
    stripe_event_id: Optional[str] = Field(default=None, max_length=255)
    stripe_event_type: Optional[str] = Field(default=None, max_length=100)
    current_period_start: Optional[datetime] = None
    current_period_end: Optional[datetime] = None


class BillingOrgResolveBody(BaseModel):
    """A verified external identity as leaf_website's Stripe webhook knows it
    (the org OWNER's Auth0 ``sub``). POSTed in the body, never in the URL, so
    the subject stays out of access logs."""
    external_authority: str = Field(default="auth0", min_length=1, max_length=100)
    external_subject: str = Field(min_length=1, max_length=500)


def _require_billing_sync_caller(x_billing_sync_secret: str | None) -> None:
    """The billing feed's shared fail-closed gate: flag off -> 503, secret
    unconfigured -> 503, missing/wrong secret -> 403 (constant-time, F16)."""
    if not billing.sync_enabled():
        raise HTTPException(status_code=503,
                            detail="billing tier sync is not enabled (LEAF_BILLING_SYNC_LIVE)")
    secret = billing.sync_secret()
    if not secret:
        raise HTTPException(status_code=503,
                            detail="billing tier sync not configured (no sync secret)")
    if x_billing_sync_secret is None or not hmac.compare_digest(
        x_billing_sync_secret.encode("utf-8"), secret.encode("utf-8")
    ):
        raise HTTPException(status_code=403, detail="billing sync secret required")


@router.post("/billing/org-resolve")
def billing_org_resolve(body: BillingOrgResolveBody,
                        x_billing_sync_secret: str | None = Header(default=None)):
    """Resolve a verified external identity to its platform org UUID
    (contract/BILLING.md §6 durable linkage).

    leaf_website's Stripe webhook calls this ONCE per org — on the first
    subscription event with no stored linkage — and persists the returned
    UUID in its own DB (Organization.platformOrgId). Same trusted-internal-
    caller model and fail-closed gates as tier-sync; read-only (resolves a
    binding the platform already owns, writes nothing).

    404 in every unresolvable case — unknown identity (an account predating
    platform bootstrap), a non-OWNER binding (the contract keys the linkage
    on the org owner; member/reviewer identities must not enumerate), and a
    non-active org (offboarding marks the org BEFORE revoking its bindings,
    and a caller caching a UUID in that window would durably persist a
    linkage tier-sync forever answers 409 for).
    """
    _require_billing_sync_caller(x_billing_sync_secret)
    binding = store.resolve_active_identity_binding(
        body.external_authority, body.external_subject)
    if binding is None:
        raise HTTPException(status_code=404, detail="no platform org for this identity")
    role = store.active_identity_role(binding.platform_tenant_id, binding.binding_id)
    if role != "owner":
        raise HTTPException(status_code=404, detail="no platform org for this identity")
    org = store.get_org(binding.platform_tenant_id)
    if org is None or org.status != "active" or org.account_class == "production_acceptance":
        raise HTTPException(status_code=404, detail="no platform org for this identity")
    return {"org_id": str(org.org_id)}


@router.get("/orgs/{org_id}/billing/statement")
def get_billing_statement(org_id: uuid.UUID, period: str,
                          caller_org: uuid.UUID = Depends(get_org_id)):
    if org_id != caller_org or store.get_org(org_id) is None:
        raise HTTPException(status_code=404, detail="org not found")
    try:
        billing_statement.month_window(period)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=billing_statement.PERIOD_MESSAGE) from exc
    pricebook = load_pricebook()
    try:
        with db.connection() as conn:
            statement = billing_statement.build_statement(conn, org_id, period, pricebook)
    except ValueError as exc:
        if str(exc) == billing_statement.EVENT_LIMIT_MESSAGE:
            raise HTTPException(status_code=409, detail=billing_statement.EVENT_LIMIT_MESSAGE) from exc
        raise
    return {"statement": statement}


@router.get("/orgs/{org_id}/billing/statement-feed")
def get_billing_statement_feed(org_id: uuid.UUID, period: str,
                               x_billing_sync_secret: str | None = Header(default=None)):
    _require_billing_sync_caller(x_billing_sync_secret)
    org = store.get_org(org_id)
    if org is None:
        raise HTTPException(status_code=404, detail="org not found")
    if org.account_class == "production_acceptance":
        raise HTTPException(status_code=409,
                            detail="production acceptance organization is excluded from billing")
    return get_billing_statement(org_id, period, caller_org=org_id)


@router.post("/orgs/{org_id}/billing/tier-sync")
def billing_tier_sync(org_id: uuid.UUID, body: BillingTierSyncBody,
                      x_billing_sync_secret: str | None = Header(default=None)):
    """Update the org's STORED tier from subscription facts (idempotent).

    Operator-gated and fail-closed at every step: flag off -> 503, secret
    unconfigured -> 503, wrong secret -> 403 (constant-time compare, F16),
    unknown org -> 404, non-active org -> 409 (billing must never resurrect
    an offboarding/deleted org). The derived tier is validated against the
    frozen claim-mintable subset before the write.
    """
    _require_billing_sync_caller(x_billing_sync_secret)

    bt = billing.server_billing_tiers()
    tier = bt.derive_tier(body.plan, body.subscription_active, body.subscription_status)
    if tier not in bt.CLAIM_TIERS:  # unreachable by construction; belt over the write
        raise HTTPException(status_code=503, detail="derived tier outside frozen vocabulary")

    try:
        result = unit_economics.record_billing_tier_event(
            org_id,
            tier,
            plan=body.plan,
            subscription_active=body.subscription_active,
            subscription_status=body.subscription_status,
            stripe_subscription_id=body.stripe_subscription_id,
            stripe_event_id=body.stripe_event_id,
            stripe_event_type=body.stripe_event_type,
            current_period_start=body.current_period_start,
            current_period_end=body.current_period_end,
        )
    except unit_economics.BillingOrgMissing as exc:
        raise HTTPException(status_code=404, detail="org not found") from exc
    except unit_economics.BillingOrgAcceptance as exc:
        raise HTTPException(
            status_code=409,
            detail="production acceptance organization is excluded from billing; tier not updated",
        ) from exc
    except unit_economics.BillingOrgInactive as exc:
        raise HTTPException(
            status_code=409,
            detail=f"organization is not active (status={exc}); tier not updated",
        ) from exc
    except unit_economics.LedgerConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if result["applied"]:
        _emit_org_event("billing.tier_changed", str(org_id), {
            "from_tier": result["previous_tier"], "to_tier": result["tier"]})
    return {
        **result,
        "stripe_subscription_id": body.stripe_subscription_id,
        "stripe_event_id": body.stripe_event_id,
    }


def _emit_org_event(name: str, org_id: str, labels=None) -> None:
    """Best-effort enterprise/revenue product event (P2): near-zero volume,
    high value (org.created / billing.tier_changed / org.offboarded).
    NEVER raises; a standalone platform process without server/ on sys.path
    simply skips (ImportError caught)."""
    try:
        import telemetry_sink

        telemetry_sink.emit(
            name,
            tenant_id=org_id,
            tenant_kind="account",
            session_id="server",
            labels=labels,
        )
    except Exception:  # noqa: BLE001 - telemetry never touches org lifecycle
        pass
