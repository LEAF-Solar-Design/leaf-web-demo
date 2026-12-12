"""Authenticated canonical project drawing context and checkout endpoints."""
from __future__ import annotations

import logging
import math
import re
from typing import Annotated, Optional, Literal, List
from uuid import UUID, uuid5

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from starlette.responses import Response
from psycopg import Error as PostgresError
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, field_validator

import deps
from demo_actor import DemoActorRefused, is_demo_context, resolve_demo_actor, require_demo_project
import solar_project_context as service
from envelopes import ErrorCode, err_envelope, with_envelope_fields

router = APIRouter()
_LOG = logging.getLogger(__name__)
_NO_STORE = {"Cache-Control": "no-store"}
_PROJECT_DRAWING_PATH = re.compile(
    r"^/api/projects/[^/]+/(?:solar-layout|drawing-versions/sample|drawing-versions/[^/]+/context|drawings/[^/]+/checkout|"
    r"drawings/[^/]+/versions/[^/]+/(?:physical|solar-reads|solar-schedule-comparison|"
    r"solar-engineering-comparison|imports/solaredge-pdf(?:/report)?|editor(?:/restore|/cad-sync)?|dxf|solar-layout(?:/operations)?)|"
    r"drawings/[^/]+/solar-artifacts/[^/]+)/?$")
_FAILURES = {
    "demo_actor_refused": (403, False),
    "SIP_R1_INVALID_BINDING": (400, False), "SIP_R1_CONTEXT_NOT_FOUND": (404, False),
    "SIP_R1_PROJECT_FORBIDDEN": (403, False), "SIP_R1_CANONICAL_AUTHORITY_REQUIRED": (409, False),
    "SIP_R1_INTAKE_PROOF_REQUIRED": (409, False), "SIP_R1_INTAKE_REFERENCE_INVALID": (500, False),
    "SIP_R1_INTAKE_DIGEST_MISMATCH": (500, False), "SIP_R1_INTAKE_INVALID": (500, False),
    "SIP_R1_INTAKE_UNAVAILABLE": (503, True), "SIP_R1_STORE_UNAVAILABLE": (503, True),
    "SIP_R1_CHECKOUT_PARAMS_INVALID": (400, False), "SIP_R1_CHECKOUT_CONFLICT": (409, True),
    "SIP_R1_PROJECT_ARCHIVED": (409, False),
    "SIP_R1_CHECKOUT_REQUIRED": (409, False), "SIP_R1_CHECKOUT_EXPIRED": (409, False),
    "SIP_R1_CHECKOUT_DENIED": (403, False), "SIP_R1_CHECKOUT_STALE": (409, False),
    "SIP_R1_CHECKOUT_UNAVAILABLE": (503, True), "SIP_R1_FENCE_EXHAUSTED": (409, False),
    "SIP_R1_WRITES_DRAINED": (503, True), "SIP_R1_STALE_VERSION": (409, False), "SIP_R1_INTERNAL": (500, False),
    "SIP_R2_PUBLICATION_PARAMS_INVALID": (400, False),
    "SIP_R2_IDEMPOTENCY_CONFLICT": (409, False),
    "SIP_R2_PUBLICATION_REQUIRED": (409, False),
    "PROJECT_LAYOUT_INITIAL_REQUIRES_EMPTY_PROJECT": (409, False),
}


async def no_store_responses(request: Request, call_next):
    """Keep authentication and validation responses on these paths uncached too."""
    response = await call_next(request)
    if request.url.path == "/api/projects/blank-drawing" or _PROJECT_DRAWING_PATH.fullmatch(request.url.path):
        response.headers["Cache-Control"] = "no-store"
    return response


class CheckoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    holder: Optional[StrictStr] = Field(default=None, min_length=1, max_length=200)
    ttl_s: float = Field(default=3600, gt=0, le=86400, allow_inf_nan=False)
    takeover: StrictBool = False

    @field_validator("ttl_s", mode="before")
    @classmethod
    def numeric_ttl(cls, value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("TTL must be numeric")
        try:
            if not math.isfinite(value):
                raise ValueError("TTL must be finite")
        except OverflowError:
            raise ValueError("TTL must be finite") from None
        return value


class BlankDrawingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: Literal["current_project", "new_project"] = "current_project"
    project_id: Optional[UUID] = None
    name: Optional[StrictStr] = Field(default=None, min_length=1, max_length=120)
    layers: Optional[List[StrictStr]] = None
    insunits: Optional[StrictInt] = Field(default=None, ge=0, le=24)


@router.post("/api/projects/blank-drawing", status_code=201)
def blank_drawing_route(req: BlankDrawingRequest,
                        tenant=Depends(deps.require_active_tenant),
                        authority_session_id: Optional[str] = Header(default=None, alias="X-Authority-Session-Id"),
                        authority_turn_id: Optional[str] = Header(default=None, alias="X-Authority-Turn-Id"),
                        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
                        x_checkout_capability: Optional[str] = Header(default=None)):
    import entitlements
    import session_policy
    import session_store
    import project_blank_drawing as blank

    resolved = deps.backedge_run_identity(tenant, authority_session_id, authority_turn_id)
    if resolved is None:
        raise HTTPException(status_code=403, detail="active turn authority required")
    tier = entitlements.resolve_tier(resolved)
    roles, elevated = entitlements.resolve_roles(resolved)
    if not entitlements.entitlements_for(tier, roles, elevated).get("run_write", False):
        raise HTTPException(status_code=403, detail="entitlement_required")
    key = (idempotency_key or "").strip()
    if not key or len(key) > 128:
        raise HTTPException(status_code=422, detail="Idempotency-Key required")
    request_id = uuid5(UUID(str(resolved)), "blank-drawing:" + key)
    backedge = bool(getattr(tenant, "backedge", False))
    auto_checkout = False
    project_id = req.project_id
    if backedge:
        session = session_store.get_session(authority_session_id)
        if (not isinstance(session, dict) or session.get("project_id") is None
                or session_policy.get_policy(authority_session_id, str(resolved)) != "studio_direct"):
            raise HTTPException(status_code=403, detail="checkout_custody_required")
        try:
            if service.platform_link.require_project_session_access(session, resolved, write=True) is None:
                raise HTTPException(status_code=403, detail="project access denied")
        except service.platform_link.ProjectSessionForbidden:
            raise HTTPException(status_code=403, detail="project access denied") from None
        if project_id is not None and str(project_id) != str(session["project_id"]):
            raise HTTPException(status_code=409, detail="selected project mismatch")
        project_id = UUID(str(session["project_id"]))
        auto_checkout = True
    if req.target == "current_project" and project_id is None:
        raise HTTPException(status_code=422, detail="project_id required")

    def operation():
        if req.target == "new_project":
            return blank.create_as_new_project(resolved, name=req.name or "Blank project",
                layers=req.layers or ("0",), insunits=req.insunits, request_id=request_id)
        return blank.create_in_current_project(resolved, project_id, name=req.name or "blank",
            layers=req.layers or ("0",), insunits=req.insunits, request_id=request_id,
            auto_checkout=auto_checkout, capability=x_checkout_capability)

    try:
        return JSONResponse(status_code=201, content=with_envelope_fields(operation()), headers=_NO_STORE)
    except service.platform_link.ProjectSessionForbidden:
        raise HTTPException(status_code=403, detail="project access denied") from None
    except service.ProjectContextError as exc:
        return _dispatch(lambda: (_ for _ in ()).throw(exc))
    except ValueError as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc)}, headers=_NO_STORE)

def _headers(tenant, project_id, org_header, project_header):
    try:
        actor = resolve_demo_actor(tenant)
        if actor is not None:
            require_demo_project(actor, project_id)
            if ((org_header is not None and str(org_header) != str(actor.org_id))
                    or (project_header is not None and project_header != actor.project_id)):
                raise DemoActorRefused()
            return
    except DemoActorRefused:
        raise service.ProjectContextError("demo_actor_refused") from None
    except Exception:
        service.refuse("STORE_UNAVAILABLE")
    if (org_header is not None and str(org_header) != str(tenant)) or (
            project_header is not None and project_header != project_id):
        service.refuse("CONTEXT_NOT_FOUND")


def _identity(tenant, project_id, drawing_id):
    try:
        actor = resolve_demo_actor(tenant)
    except DemoActorRefused:
        raise service.ProjectContextError("demo_actor_refused") from None
    except Exception:
        if is_demo_context(tenant):
            service.refuse("STORE_UNAVAILABLE")
        raise
    return {"organization_id": str(actor.org_id if actor is not None else tenant), "project_id": str(project_id),
            "drawing_id": str(drawing_id)}


def _dispatch(operation):
    try:
        result = operation()
        if isinstance(result, Response):
            return result
        return JSONResponse(content=with_envelope_fields(result), headers=_NO_STORE)
    except service.ProjectContextError as exc:
        reason = exc.reason_code
        if reason not in _FAILURES:
            reason = "SIP_R1_INTERNAL"
        status, retry = _FAILURES[reason]
        code = ErrorCode.FORBIDDEN if status == 403 else (
            ErrorCode.INTERNAL if status >= 500 else ErrorCode.BAD_PARAMS)
        body = err_envelope(code, "Project drawing operation unavailable.", retry)
        body["error"]["reason_code"] = reason
        if reason == "SIP_R1_CHECKOUT_CONFLICT":
            body.update(acquired=False, locked_by=exc.checkout.holder if exc.checkout else None,
                        checkout=service.public_checkout(exc.checkout))
        return JSONResponse(content=body, status_code=status, headers=_NO_STORE)
    except HTTPException as exc:
        return JSONResponse(content={"detail": exc.detail}, status_code=exc.status_code,
                            headers=_NO_STORE)
    except Exception:
        return _dispatch(lambda: service.refuse("INTERNAL"))


def _add_solve_history(context, preparation):
    from leaf_platform.project_solve_history import latest_by_frame

    frames = preparation["frames"]
    try:
        history = latest_by_frame(
            context.binding, context.intake_sha256, preparation["graph_sha256"],
            [frame["id"] for frame in frames],
        )
    except (PostgresError, RuntimeError) as exc:
        _LOG.warning("project_solve_history_unavailable exception_type=%s", type(exc).__name__)
        preparation["solve_history_available"] = False
        return
    preparation["solve_history_available"] = True
    for frame in frames:
        frame["latest_solve"] = history.get(frame["id"])


class SampleDrawingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


@router.post("/api/projects/{project_id}/drawing-versions/sample")
def sample_drawing_route(
    project_id: UUID,
    req: Optional[SampleDrawingRequest] = None,
    tenant=Depends(deps.require_active_tenant),
    idempotency_key: Optional[str] = Header(default=None),
):
    del req
    import studio_trial  # noqa: PLC0415
    import write_loop  # noqa: PLC0415

    key = (idempotency_key or "").strip()
    if not key or len(key) > 200:
        raise HTTPException(
            status_code=422,
            detail="Idempotency-Key header is required (1-200 chars)",
            headers=_NO_STORE,
        )
    refusal = write_loop.drawing_mutations_refusal()
    if refusal is not None:
        return JSONResponse(
            content=with_envelope_fields(
                {"detail": "drawing mutations temporarily unavailable", "reason_code": refusal}
            ),
            status_code=503,
            headers=_NO_STORE,
        )

    def operation():
        org_id, actor_binding_id = service._access(tenant, project_id, write=True)
        request_id = uuid5(project_id, f"project-sample-req:{key}")
        idem_key = f"sip-r2:{request_id}"
        drawing_id = uuid5(project_id, f"project-sample:{key}")

        def tx(cur):
            cur.execute(
                "SELECT project_id FROM projects WHERE org_id = %s AND project_id = %s AND deleted_at IS NULL FOR UPDATE",
                (org_id, project_id),
            )
            if cur.fetchone() is None:
                return JSONResponse(content={"detail": "project not found"}, status_code=404, headers=_NO_STORE)
            cur.execute(
                "SELECT drawing_id, version_id, seq FROM drawing_versions "
                "WHERE org_id = %s AND project_id = %s AND idempotency_key = %s AND deleted_at IS NULL LIMIT 1",
                (org_id, project_id, idem_key),
            )
            existing = cur.fetchone()
            if existing is not None:
                return JSONResponse(
                    content={
                        "drawing_id": str(existing["drawing_id"]),
                        "version_id": str(existing["version_id"]),
                        "seq": int(existing["seq"]),
                        "replayed": True,
                    },
                    status_code=200,
                    headers=_NO_STORE,
                )
            cur.execute(
                "SELECT 1 FROM drawing_versions WHERE org_id = %s AND project_id = %s AND deleted_at IS NULL LIMIT 1",
                (org_id, project_id),
            )
            if cur.fetchone() is not None:
                return JSONResponse(
                    content={"detail": "project already has a drawing", "reason_code": "project_already_has_drawing"},
                    status_code=409,
                    headers=_NO_STORE,
                )
            drawing_id_s, version_id_s = studio_trial.publish_sample_drawing(
                cur,
                sample_drawing_id="rooftop_demo",
                org_id=org_id,
                project_id=project_id,
                actor_binding_id=actor_binding_id,
                drawing_id=drawing_id,
                request_id=request_id,
                created_by="project_sample",
                extra_proof={"source_kind": "project_sample"},
            )
            return JSONResponse(
                content={"drawing_id": drawing_id_s, "version_id": version_id_s, "seq": 1, "replayed": False},
                status_code=201,
                headers=_NO_STORE,
            )

        return studio_trial._platform_transaction(tx)

    return _dispatch(operation)


@router.get("/api/projects/{project_id}/drawing-versions/{input_version_id}/context")
def context_route(project_id: UUID, input_version_id: UUID, drawing_id: Optional[UUID] = None,
                  tenant=Depends(deps.require_active_tenant),
                  x_org_id: Optional[UUID] = Header(default=None),
                  x_project_id: Optional[UUID] = Header(default=None), *,
                  prepare_solve: bool = False, solve_frame: Optional[str] = None):
    def operation():
        _headers(tenant, project_id, x_org_id, x_project_id)
        context = service.resolve_context(tenant, project_id, input_version_id, drawing_id=drawing_id)
        binding = context.binding
        identity = _identity(binding.organization_id, binding.project_id, binding.drawing_id)
        identity.update(input_version_id=str(binding.input_version_id),
                        head_version_id=str(binding.head_version_id), is_head=binding.is_head,
                        intake_sha256=context.intake_sha256)
        from solar_drawing_roles import discover_roles
        result = {"context": identity, "intake": context.intake,
                  "role_discovery": discover_roles(context.intake)}
        if prepare_solve or solve_frame is not None:
            from solar_project_solve_preparation import prepare_solve as prepare
            preparation = prepare(context.intake, solve_frame, is_head=binding.is_head)
            if preparation["available"] and solve_frame is None:
                from leaf_cloud_grants import solver_connection_refs
                references = solver_connection_refs(str(binding.organization_id))
                if references is not None:
                    preparation["solver_connection_refs"] = references
                _add_solve_history(context, preparation)
            result["solve_preparation"] = preparation
        return result
    return _dispatch(operation)


@router.get("/api/projects/{project_id}/drawings/{drawing_id}/checkout")
def status_route(project_id: UUID, drawing_id: UUID, tenant=Depends(deps.require_active_tenant),
                 x_org_id: Optional[UUID] = Header(default=None),
                 x_project_id: Optional[UUID] = Header(default=None)):
    def operation():
        _headers(tenant, project_id, x_org_id, x_project_id)
        state = service.checkout_status(tenant, project_id, drawing_id)
        lease = state.checkout
        if lease is not None and lease.expires_at <= state.observed_at:
            lease = None
        return {**_identity(state.organization_id, project_id, drawing_id),
                "checkout": service.public_checkout(lease)}
    return _dispatch(operation)


# Archive enforcement must live in the service/store mutation transaction.
# A router preflight both releases the project lock too early and bypasses the
# service's injected store (including stores without archive state).
@router.post("/api/projects/{project_id}/drawings/{drawing_id}/checkout")
def acquire_route(project_id: UUID, drawing_id: UUID, req: Optional[CheckoutRequest] = None,
                  tenant=Depends(deps.require_active_tenant),
                  x_org_id: Optional[UUID] = Header(default=None),
                  x_project_id: Optional[UUID] = Header(default=None),
                  x_checkout_capability: Optional[str] = Header(default=None)):
    def operation():
        _headers(tenant, project_id, x_org_id, x_project_id)
        request = req or CheckoutRequest()
        lease, token = service.acquire_project_checkout(tenant, project_id, drawing_id,
            holder=request.holder, ttl_s=request.ttl_s, checkout_capability_token=x_checkout_capability,
            takeover=request.takeover)
        return {**_identity(lease.organization_id, project_id, drawing_id), "acquired": True,
                "checkout": service.public_checkout(lease), "checkout_capability": token}
    return _dispatch(operation)


async def _no_delete_body(request: Request):
    if await request.body():
        raise HTTPException(status_code=422, detail="Release accepts no body", headers=_NO_STORE)


@router.delete("/api/projects/{project_id}/drawings/{drawing_id}/checkout",
               dependencies=[Depends(_no_delete_body)])
def release_route(project_id: UUID, drawing_id: UUID, tenant=Depends(deps.require_active_tenant),
                  x_org_id: Optional[UUID] = Header(default=None),
                  x_project_id: Optional[UUID] = Header(default=None),
                  x_checkout_capability: Optional[str] = Header(default=None)):
    def operation():
        _headers(tenant, project_id, x_org_id, x_project_id)
        released = service.release_project_checkout(tenant, project_id, drawing_id,
            checkout_capability_token=x_checkout_capability)
        return {**_identity(tenant, project_id, drawing_id), "released": released, "checkout": None}
    return _dispatch(operation)


# Browser edits publish both immutable DXF bytes and their derived intake in
# the canonical project chain. The plain editor route never enters the legacy
# drawing store; the cad-sync route below (G15) also commits the edit there.
import project_drawing_editor as drawing_editor


def _editor_dispatch(operation):
    try:
        result = operation()
        return result if isinstance(result, Response) else JSONResponse(
            content=with_envelope_fields(result), headers=_NO_STORE)
    except drawing_editor.EditorError as exc:
        body = err_envelope(ErrorCode.INTERNAL if exc.status >= 500 else ErrorCode.BAD_PARAMS,
                            "Project drawing edit unavailable.", exc.retryable)
        body["error"]["reason_code"] = exc.code
        return JSONResponse(content=body, status_code=exc.status, headers=_NO_STORE)
    except service.ProjectContextError as exc:
        def refused():
            raise exc
        return _dispatch(refused)
    except Exception:
        return _dispatch(lambda: service.refuse("INTERNAL"))


async def _editor_request(request, *, restore=False, layout=False, initial=False, physical_operation=False):
    expected = "application/json" if restore or layout or initial or physical_operation else "application/dxf"
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != expected:
        raise drawing_editor.EditorError("PROJECT_EDITOR_MEDIA_TYPE_REFUSED", 415)
    maximum = 2 * 1024 * 1024 if initial or physical_operation else (4096 if restore or layout else drawing_editor.MAX_DXF_BYTES)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > maximum:
        raise drawing_editor.EditorError("PROJECT_EDITOR_TOO_LARGE", 413)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > maximum:
            raise drawing_editor.EditorError("PROJECT_EDITOR_TOO_LARGE", 413)
        raw.extend(chunk)
    if not restore and not layout and not initial and not physical_operation:
        return bytes(raw)
    try:
        import json
        body = json.loads(bytes(raw).decode("utf-8"), object_pairs_hook=service._object_pairs,
                          parse_constant=service._nonfinite)
        if layout or initial or physical_operation:
            import project_solar_materialization
            if physical_operation:
                return project_solar_materialization.operation_parameters(body)
            return (project_solar_materialization.initial_parameters(body) if initial else
                    project_solar_materialization.parameters(body))
        if type(body) is not dict or set(body) != {"version_id"}:
            raise ValueError()
        return drawing_editor.request_uuid(body["version_id"])
    except drawing_editor.EditorError:
        raise
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise drawing_editor.EditorError("PROJECT_EDITOR_REQUEST_INVALID") from None


@router.get("/api/projects/{project_id}/drawings/{drawing_id}/versions/{version_id}/dxf")
def project_editor_source_route(project_id: UUID, drawing_id: UUID, version_id: UUID,
        tenant=Depends(deps.require_active_tenant),
        x_org_id: Optional[UUID] = Header(default=None),
        x_project_id: Optional[UUID] = Header(default=None)):
    def operation():
        _headers(tenant, project_id, x_org_id, x_project_id)
        raw, digest = drawing_editor.read_dxf(tenant, project_id, drawing_id, version_id,
                                              export_sample=True)
        return Response(content=raw, media_type="application/dxf", headers={**_NO_STORE,
            "X-Content-Type-Options": "nosniff", "X-Leaf-Source-Sha256": digest,
            "Content-Disposition": 'attachment; filename="drawing.dxf"'})
    return _editor_dispatch(operation)


async def _project_editor_write(request, tenant, project_id, drawing_id, parent_version_id,
                                org_header, project_header, capability, idempotency_key, *, restore):
    try:
        _headers(tenant, project_id, org_header, project_header)
        # Authorize before reading/parsing up to16MiB from an untrusted caller.
        service._access(tenant, project_id, write=True)
        request_id = drawing_editor.request_uuid(idempotency_key)
        body = await _editor_request(request, restore=restore)
    except (service.ProjectContextError, drawing_editor.EditorError) as exc:
        def refused():
            raise exc
        return _editor_dispatch(refused)
    operation = drawing_editor.restore_dxf if restore else drawing_editor.save_dxf
    return await run_in_threadpool(_editor_dispatch, lambda: operation(
        tenant, project_id, drawing_id, parent_version_id, body,
        request_id=request_id, capability=capability))


@router.get("/api/projects/{project_id}/solar-layout")
def project_initial_solar_layout_source_route(project_id: UUID,
        tenant=Depends(deps.require_active_tenant),
        x_org_id: Optional[UUID] = Header(default=None), x_project_id: Optional[UUID] = Header(default=None)):
    import project_solar_materialization as layout
    def operation():
        _headers(tenant, project_id, x_org_id, x_project_id)
        return layout.initial_layout_source(tenant, project_id)
    return _editor_dispatch(operation)


@router.post("/api/projects/{project_id}/solar-layout")
async def project_initial_solar_layout_route(project_id: UUID, request: Request,
        tenant=Depends(deps.require_active_tenant),
        x_org_id: Optional[UUID] = Header(default=None), x_project_id: Optional[UUID] = Header(default=None),
        idempotency_key: Optional[str] = Header(default=None)):
    import project_solar_materialization as layout
    try:
        _headers(tenant, project_id, x_org_id, x_project_id)
        service._access(tenant, project_id, write=True)
        request_id = drawing_editor.request_uuid(idempotency_key)
        body = await _editor_request(request, initial=True)
    except (service.ProjectContextError, drawing_editor.EditorError) as exc:
        def refused():
            raise exc
        return _editor_dispatch(refused)
    return await run_in_threadpool(_editor_dispatch, lambda: layout.publish_initial_layout(
        tenant, project_id, body, request_id=request_id))


@router.get("/api/projects/{project_id}/drawings/{drawing_id}/versions/{parent_version_id}/solar-layout")
def project_solar_layout_source_route(project_id: UUID, drawing_id: UUID, parent_version_id: UUID,
        tenant=Depends(deps.require_active_tenant),
        x_org_id: Optional[UUID] = Header(default=None), x_project_id: Optional[UUID] = Header(default=None),
        frame_offset: Optional[int] = None):
    import project_solar_materialization as layout
    def operation():
        _headers(tenant, project_id, x_org_id, x_project_id)
        return layout.current_layout_source(tenant, project_id, drawing_id, parent_version_id,
                                            frame_offset=frame_offset)
    return _editor_dispatch(operation)


@router.post("/api/projects/{project_id}/drawings/{drawing_id}/versions/{parent_version_id}/solar-layout")
async def project_solar_layout_route(project_id: UUID, drawing_id: UUID, parent_version_id: UUID,
        request: Request, tenant=Depends(deps.require_active_tenant),
        x_org_id: Optional[UUID] = Header(default=None), x_project_id: Optional[UUID] = Header(default=None),
        x_checkout_capability: Optional[str] = Header(default=None),
        idempotency_key: Optional[str] = Header(default=None)):
    import project_solar_materialization as layout
    try:
        _headers(tenant, project_id, x_org_id, x_project_id)
        service._access(tenant, project_id, write=True)
        request_id = drawing_editor.request_uuid(idempotency_key)
        body = await _editor_request(request, layout=True)
    except (service.ProjectContextError, drawing_editor.EditorError) as exc:
        def refused():
            raise exc
        return _editor_dispatch(refused)
    return await run_in_threadpool(_editor_dispatch, lambda: layout.publish_layout(
        tenant, project_id, drawing_id, parent_version_id, body,
        request_id=request_id, capability=x_checkout_capability))


@router.post("/api/projects/{project_id}/drawings/{drawing_id}/versions/{parent_version_id}/solar-layout/operations")
async def project_solar_operation_route(project_id: UUID, drawing_id: UUID, parent_version_id: UUID,
        request: Request, tenant=Depends(deps.require_active_tenant),
        x_org_id: Optional[UUID] = Header(default=None), x_project_id: Optional[UUID] = Header(default=None),
        x_checkout_capability: Optional[str] = Header(default=None),
        idempotency_key: Optional[str] = Header(default=None)):
    import project_solar_materialization as layout
    try:
        _headers(tenant, project_id, x_org_id, x_project_id)
        service._access(tenant, project_id, write=True)
        request_id = drawing_editor.request_uuid(idempotency_key)
        body = await _editor_request(request, physical_operation=True)
    except (service.ProjectContextError, drawing_editor.EditorError) as exc:
        def refused():
            raise exc
        return _editor_dispatch(refused)
    return await run_in_threadpool(_editor_dispatch, lambda: layout.publish_operation(
        tenant, project_id, drawing_id, parent_version_id, body,
        request_id=request_id, capability=x_checkout_capability))


@router.post("/api/projects/{project_id}/drawings/{drawing_id}/versions/{parent_version_id}/editor")
async def project_editor_save_route(project_id: UUID, drawing_id: UUID, parent_version_id: UUID,
        request: Request, tenant=Depends(deps.require_active_tenant),
        x_org_id: Optional[UUID] = Header(default=None),
        x_project_id: Optional[UUID] = Header(default=None),
        x_checkout_capability: Optional[str] = Header(default=None),
        idempotency_key: Optional[str] = Header(default=None)):
    return await _project_editor_write(request, tenant, project_id, drawing_id, parent_version_id,
        x_org_id, x_project_id, x_checkout_capability, idempotency_key, restore=False)


@router.post("/api/projects/{project_id}/drawings/{drawing_id}/versions/{parent_version_id}/editor/restore")
async def project_editor_restore_route(project_id: UUID, drawing_id: UUID, parent_version_id: UUID,
        request: Request, tenant=Depends(deps.require_active_tenant),
        x_org_id: Optional[UUID] = Header(default=None),
        x_project_id: Optional[UUID] = Header(default=None),
        x_checkout_capability: Optional[str] = Header(default=None),
        idempotency_key: Optional[str] = Header(default=None)):
    return await _project_editor_write(request, tenant, project_id, drawing_id, parent_version_id,
        x_org_id, x_project_id, x_checkout_capability, idempotency_key, restore=True)


# G15: the drawing store is the source of truth for CAD hosts (AutoCAD Pull reads
# only it). A project-editor Save that carries the engine's mutation plan commits
# to BOTH stores here, under both single-writer locks: the caller's project
# checkout (X-Checkout-Capability) and a store checkout this route takes and
# releases itself. Order: validate the plan against the store head (dry run, store
# lock held), commit the project version, then the store version. A store head
# whose content the plan does not fit refuses STORE_DIVERGED before anything is
# written. A retry with the same Idempotency-Key replays both halves: the store
# version carries workitem_id project-save:<key>. A drawing with no account
# import (nothing for a CAD host to be bound to) saves to the project only.
_CAD_SYNC_HOLDER = "studio-project-save"
_CAD_SYNC_LOCK_TTL_S = 120


def _store_refusal(refusal):
    body = err_envelope(ErrorCode.INTERNAL if refusal.status >= 500 else ErrorCode.BAD_PARAMS,
                        refusal.message, refusal.retryable)
    body["error"]["reason_code"] = refusal.code
    return JSONResponse(content=body, status_code=refusal.status, headers=_NO_STORE)


def _cad_sync_log(event, store_id, **fields):
    # The app's stderr reaches CloudWatch; module loggers below WARNING handlers do not.
    import sys
    detail = " ".join(f"{key}={str(value)[:400]!r}" for key, value in fields.items())
    print(f"[cad-sync] {event} drawing={store_id} {detail}", file=sys.stderr, flush=True)


def _response_json(response):
    import json
    try:
        return json.loads(bytes(response.body).decode("utf-8"))
    except Exception:  # noqa: BLE001 - a malformed refusal body maps to the generic refusal
        return None


def _cad_sync(tenant, project_id, drawing_id, parent_version_id, raw, source_digest, plan,
              request_id, capability):
    import io
    import types
    from routers import drawings as store_routes  # imports write_loop, which puts da/ on sys.path
    import store  # da/store.py
    import project_store_sync as sync

    def save_project():
        # Idempotent on request_id: a retry replays the committed version.
        return drawing_editor.save_dxf(tenant, project_id, drawing_id, parent_version_id, raw,
                                       request_id=request_id, capability=capability)

    org_id, _actor = service._access(tenant, project_id, write=True)
    graph = service.graph_store()
    root = graph.import_root_provenance(org_id, project_id, drawing_id, parent_version_id)
    source = sync.store_source(root)
    # The store routes authorise their checkout capability against the caller's own
    # authenticated TenantContext (checkout_capability._subject_of), so the store half
    # runs as that tenant object, never a bare id string; a caller acting for another
    # org (a demo actor) has no store of its own here and saves to the project only.
    if (source is None or root.get("source", {}).get("tenant_id") != str(org_id)
            or str(tenant) != str(org_id)):
        return {**save_project(), "store": {"status": "unbound"}}
    digest = str(source_digest or "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise drawing_editor.EditorError("PROJECT_EDITOR_REQUEST_INVALID")
    store_id, store_tenant, store_key = source[0], tenant, str(org_id)
    workitem = sync.save_workitem(request_id, drawing_id, digest)
    backend = store_routes._backend(store_key)

    def linked():
        return sync.linked_store_entry(store.load_manifest(backend, store_key, store_id), workitem)

    def synced(result, entry, **extra):
        return {**result, "store": {"status": "synced", "drawing_id": store_id, "version": int(entry["v"]),
                                    "plan_sha256": entry.get("plan_sha256"), **extra}}

    def partial(result, refusal):
        # The project version is saved; the AutoCAD side is not. Say both.
        return JSONResponse(status_code=refusal.status, headers=_NO_STORE, content=with_envelope_fields({
            **result, "store": {"status": "failed", "drawing_id": store_id, "reason_code": refusal.code,
                                "message": refusal.message, "retryable": refusal.retryable}}))

    no_plan = sync.StoreSyncRefusal(
        "STORE_PLAN_MISSING", 409,
        "Saved in Studio, but AutoCAD cannot Pull this version: the drawing store kept it without a plan. "
        "Publish from AutoCAD to resynchronise.")

    prior = linked()
    if prior is not None:
        # Replay: the store half already committed for this exact save.
        result = save_project()
        return synced(result, prior, replayed=True) if sync.entry_has_plan(prior) else partial(result, no_plan)
    project_done = graph.publication_exists(org_id, project_id, drawing_id, request_id)

    lock = store_routes.acquire_checkout_route(
        store_id, store_routes.CheckoutRequest(holder=_CAD_SYNC_HOLDER, ttl_s=_CAD_SYNC_LOCK_TTL_S),
        tenant_id=store_tenant, x_checkout_capability=None)
    if isinstance(lock, Response):
        refusal = sync.refusal_for_store_response(403 if lock.status_code == 409 else lock.status_code,
                                                  _response_json(lock))
        _cad_sync_log("lock_refused", store_id, status=lock.status_code, body=_response_json(lock))
        return partial(save_project(), refusal) if project_done else _store_refusal(refusal)
    store_capability = lock["checkout_capability"]
    result = None
    try:
        try:
            head, _key = store.resolve_version(backend, store_key, store_id, "head")
            link = {"workitem_id": workitem}

            def store_write(commit):
                upload = types.SimpleNamespace(file=io.BytesIO(raw), filename="drawing.dxf")
                return store_routes.save_plan_version_impl(
                    store_id, upload, int(head), digest, plan, store_tenant, store_capability,
                    project_link=link, commit=commit)

            refused = store_write(False)
        except Exception:  # noqa: BLE001 - a store fault before any write
            import traceback
            _cad_sync_log("validate_raised", store_id, trace=traceback.format_exc()[-1500:])
            refused = JSONResponse(status_code=503, content={})
        if refused is not None:
            refusal = sync.refusal_for_store_response(refused.status_code, _response_json(refused))
            _cad_sync_log("validate_refused", store_id, status=refused.status_code, body=_response_json(refused))
            # A retry whose project half already committed must still report that save.
            return partial(save_project(), refusal) if project_done else _store_refusal(refusal)
        result = save_project()
        try:
            written = store_write(True)
        except Exception:  # noqa: BLE001 - the project half is committed; report the partial save
            import traceback
            _cad_sync_log("commit_raised", store_id, trace=traceback.format_exc()[-1500:])
            written = None
        status = written.status_code if isinstance(written, Response) else 500
        if status != 201:
            _cad_sync_log("commit_refused", store_id, status=status,
                          body=_response_json(written) if written is not None else None)
            refusal = sync.refusal_for_store_response(status, _response_json(written) if written is not None else None)
            return partial(result, sync.StoreSyncRefusal(refusal.code, refusal.status, refusal.message, True))
        entry = linked()
        if entry is None or not sync.entry_has_plan(entry):
            # A 201 is not proof of a pullable version: the store can keep it without its plan.
            return partial(result, no_plan)
        body = _response_json(written) or {}
        return synced(result, entry, commit=body.get("commit"))
    finally:
        try:
            store_routes.release_checkout_route(store_id, tenant_id=store_tenant,
                                                x_checkout_capability=store_capability)
        except Exception:  # noqa: BLE001 - the lease expires on its own; never mask the save outcome
            _LOG.warning("cad_sync_store_release_failed drawing=%s", store_id)


@router.post("/api/projects/{project_id}/drawings/{drawing_id}/versions/{parent_version_id}/editor/cad-sync")
def project_editor_cad_sync_route(project_id: UUID, drawing_id: UUID, parent_version_id: UUID,
        file: UploadFile = File(...), source_digest: str = Form(...), plan: str = Form(...),
        tenant=Depends(deps.require_active_tenant),
        x_org_id: Optional[UUID] = Header(default=None),
        x_project_id: Optional[UUID] = Header(default=None),
        x_checkout_capability: Optional[str] = Header(default=None),
        idempotency_key: Optional[str] = Header(default=None)):
    def operation():
        _headers(tenant, project_id, x_org_id, x_project_id)
        service._access(tenant, project_id, write=True)
        request_id = drawing_editor.request_uuid(idempotency_key)
        raw = file.file.read(drawing_editor.MAX_DXF_BYTES + 1)
        if len(raw) > drawing_editor.MAX_DXF_BYTES:
            raise drawing_editor.EditorError("PROJECT_EDITOR_TOO_LARGE", 413)
        return _cad_sync(tenant, project_id, drawing_id, parent_version_id, raw, source_digest, plan,
                         request_id, x_checkout_capability)
    return _editor_dispatch(operation)


# These output endpoints share only the existing context and response helpers.
import json
from starlette.responses import Response
from starlette.concurrency import run_in_threadpool
import solar_project_admission as output_policy
import solar_project_artifacts as output_artifacts
import solar_project_read as output_reads
import solar_project_schedule_compare as schedule_compare
import solar_project_solaredge as project_solaredge
import solar_saved_engineering_comparison as engineering_compare
from solar_design_graph import GraphValidationError

_OUTPUT_FAILURES = {
    "IMPORT_MEDIA_TYPE_REFUSED": (415, "Use a PDF source."),
    "REPORT_MEDIA_TYPE_REFUSED": (415, "Use a JSON report request."),
    "IMPORT_PDF_TOO_LARGE": (413, "The PDF exceeds the source size limit."),
    "REPORT_REQUEST_TOO_LARGE": (413, "The report request is too large."),
    "REPORT_REQUEST_INVALID": (400, "The report request is invalid."),
    "IMPORT_QUOTA_EXCEEDED": (429, "This version has reached its source limit."),
    "IMPORT_STORE_UNAVAILABLE": (503, "Project source storage is unavailable."),
    "IMPORT_WRITES_DRAINED": (503, "Project source creation is temporarily unavailable."),
    "REPORT_WRITES_DRAINED": (503, "Project report creation is temporarily unavailable."),
    "REPORT_BUSY": (503, "The PDF parser is busy. Try again shortly."),
    "REPORT_PARSE_TIMEOUT": (503, "The PDF could not be parsed within the time limit."),
    "REPORT_PARSE_UNAVAILABLE": (503, "The PDF parser is unavailable."),
    "REPORT_RESOURCE_LIMIT": (422, "The PDF exceeds an inspection resource limit."),
    "project_execution_disabled": (409, "Project Solar outputs are not enabled on this server."),
    "SIP_R6_INVALID_REQUEST": (400, "Project Solar read request is invalid."),
    "SIP_R6_REQUEST_TOO_LARGE": (413, "Project Solar read request is too large."),
    "SIP_R6_TOOL_UNSUPPORTED": (409, "This Solar read has no connected project adapter."),
    "SIP_R6_TOOL_MANIFEST_MISMATCH": (409, "The Solar tool changed. Refresh the tools and try again."),
    "SIP_R6_STALE_CURRENT": (409, "The drawing changed. Select the current version and run the tool again."),
    "ARTIFACT_STALE": (409, "The drawing changed after this file was made. Select the current version and run the tool again."),
    "SCHEDULE_COMPARISON_VERSION_MISMATCH": (409, "Select a schedule saved for each requested drawing version."),
    "SCHEDULE_COMPARISON_ARTIFACT_KIND": (409, "Select two saved electrical schedules."),
    "ARTIFACT_ID_INVALID": (400, "The project artifact reference is invalid."),
    "ARTIFACT_NOT_FOUND": (404, "The project artifact was not found."),
    "ARTIFACT_CORRUPT": (500, "The stored project artifact failed its integrity check."),
    "SIP_R6_ARTIFACT_SOURCE_MISMATCH": (500, "The project artifact does not match its source version."),
    "ARTIFACT_CONFLICT": (409, "The project artifact conflicts with an existing immutable file."),
    "ARTIFACT_STORE_UNAVAILABLE": (503, "Project artifact storage is unavailable."),
    "ARTIFACT_WRITES_DRAINED": (503, "Project artifact creation is temporarily unavailable."),
    "READ_OUTPUT_LIMIT_EXCEEDED": (500, "The Solar read result exceeds the response limit."),
    "READ_OUTPUT_INVALID": (500, "The Solar read produced an invalid result."),
    "ARTIFACT_REFERENCE_RESERVED": (500, "The Solar read produced an invalid result."),
    "SIP_R6_INTERNAL": (500, "Project Solar output is unavailable."),
}
_INVALID_ARTIFACT = frozenset(("ARTIFACT_TOO_LARGE", "ARTIFACT_FILENAME_INVALID",
    "ARTIFACT_CONTENT_MISMATCH", "ARTIFACT_INVALID", "ARTIFACT_MEDIA_TYPE_REFUSED"))
_INVALID_SOURCE = frozenset(("IMPORT_PDF_EMPTY", "IMPORT_NOT_A_PDF", "IMPORT_PDF_MALFORMED",
    "IMPORT_PDF_ENCRYPTED", "IMPORT_PDF_NO_PAGES", "IMPORT_PDF_TOO_MANY_PAGES"))


def _output_failure(reason):
    if reason in _INVALID_SOURCE:
        status, message = 400, "The source PDF is invalid."
    elif reason in _INVALID_ARTIFACT:
        status, message = 500, "The Solar read produced an invalid artifact."
    elif reason in _OUTPUT_FAILURES:
        status, message = _OUTPUT_FAILURES[reason]
    else:
        status, message = 409, "The Solar read was refused for this version."
    code = ErrorCode.INTERNAL if status >= 500 else ErrorCode.BAD_PARAMS
    retry = reason in ("ARTIFACT_STORE_UNAVAILABLE", "ARTIFACT_WRITES_DRAINED",
        "IMPORT_STORE_UNAVAILABLE", "IMPORT_WRITES_DRAINED", "REPORT_WRITES_DRAINED",
        "REPORT_BUSY", "REPORT_PARSE_TIMEOUT", "REPORT_PARSE_UNAVAILABLE")
    body = err_envelope(code, message, retry)
    if reason == "REPORT_RESOURCE_LIMIT":
        body["error"]["next_action"] = "Use a smaller report. Your saved tracking is unchanged."
    body["error"]["reason_code"] = reason
    return JSONResponse(content=body, status_code=status, headers=_NO_STORE)


def _output_dispatch(operation):
    try:
        result = operation()
        return result if isinstance(result, Response) else JSONResponse(content=result, headers=_NO_STORE)
    except service.ProjectContextError as exc:
        if exc.reason_code in _FAILURES:
            def refusal():
                raise exc
            return _dispatch(refusal)
        return _output_failure("SIP_R6_INTERNAL")
    except GraphValidationError as exc:
        return _output_failure(exc.code)
    except Exception:
        return _output_failure("SIP_R6_INTERNAL")


def _output_scope(tenant, project_id, drawing_id, org_header, project_header, version_id=None):
    try:
        proj, drawing = UUID(project_id), UUID(drawing_id)
        version = None if version_id is None else UUID(version_id)
        org = None if org_header is None else UUID(org_header)
        header_project = None if project_header is None else UUID(project_header)
    except (ValueError, TypeError, AttributeError):
        raise GraphValidationError("SIP_R6_INVALID_REQUEST") from None
    _headers(tenant, proj, org, header_project)
    return proj, drawing, version


async def _solar_read_body(request: Request):
    if not output_policy.project_runs_enabled():
        return GraphValidationError("project_execution_disabled")
    raw = bytearray()
    try:
        async for chunk in request.stream():
            if len(raw) + len(chunk) > output_reads.MAX_REQUEST_BYTES:
                return GraphValidationError("SIP_R6_REQUEST_TOO_LARGE")
            raw.extend(chunk)
        body = json.loads(bytes(raw).decode("utf-8"), object_pairs_hook=service._object_pairs,
                          parse_constant=service._nonfinite, parse_float=service._json_float)
        if (type(body) is not dict
                or set(body) - {"tool", "params", "catalog_digest", "current", "repair_damaged_metadata"}
                or type(body.get("tool")) is not str or not body["tool"]
                or type(body.get("catalog_digest")) is not str or not body["catalog_digest"]
                or type(body.get("params", {})) is not dict
                or type(body.get("current", False)) is not bool
                or type(body.get("repair_damaged_metadata", False)) is not bool
                or (body.get("current", False) and body.get("repair_damaged_metadata", False))):
            raise ValueError()
        return body
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return GraphValidationError("SIP_R6_INVALID_REQUEST")


@router.post("/api/projects/{project_id}/drawings/{drawing_id}/versions/{input_version_id}/solar-reads")
def solar_read_route(project_id: str, drawing_id: str, input_version_id: str,
                     body=Depends(_solar_read_body), tenant=Depends(deps.require_active_tenant),
                     x_org_id: Optional[str] = Header(default=None),
                     x_project_id: Optional[str] = Header(default=None)):
    def operation():
        if not output_policy.project_runs_enabled():
            raise GraphValidationError("project_execution_disabled")
        if isinstance(body, GraphValidationError):
            raise body
        proj, drawing, version = _output_scope(tenant, project_id, drawing_id,
            x_org_id, x_project_id, input_version_id)
        return output_reads.run_project_read(tenant, proj, drawing, version, body["tool"],
            body.get("params", {}), catalog_digest=body["catalog_digest"], current=body.get("current", False),
            repair_damaged_metadata=body.get("repair_damaged_metadata", False))
    return _output_dispatch(operation)


def _bounded_comparison_response(result):
    response = JSONResponse(content=with_envelope_fields({"result": result}), headers=_NO_STORE)
    if len(response.body) > output_reads.MAX_OUTPUT_BYTES:
        raise GraphValidationError("READ_OUTPUT_LIMIT_EXCEEDED")
    return response


@router.get("/api/projects/{project_id}/drawings/{drawing_id}/versions/{input_version_id}/solar-engineering-comparison")
def solar_engineering_comparison_route(
        project_id: str, drawing_id: str, input_version_id: str, compare_version_id: str,
        tenant=Depends(deps.require_active_tenant),
        x_org_id: Optional[str] = Header(default=None), x_project_id: Optional[str] = Header(default=None)):
    def operation():
        if not output_policy.project_runs_enabled():
            raise GraphValidationError("project_execution_disabled")
        proj, drawing, before = _output_scope(tenant, project_id, drawing_id,
            x_org_id, x_project_id, input_version_id)
        try:
            after = UUID(compare_version_id)
        except ValueError:
            raise GraphValidationError("SIP_R6_INVALID_REQUEST") from None
        result = engineering_compare.compare(tenant, proj, drawing, before, after)
        return _bounded_comparison_response(result)
    return _output_dispatch(operation)


@router.get("/api/projects/{project_id}/drawings/{drawing_id}/versions/{input_version_id}/solar-schedule-comparison")
def solar_schedule_comparison_route(
        project_id: str, drawing_id: str, input_version_id: str,
        compare_version_id: str, before_artifact_id: Optional[str] = None, after_artifact_id: Optional[str] = None,
        cable_offset: Optional[str] = None,
        tenant=Depends(deps.require_active_tenant),
        x_org_id: Optional[str] = Header(default=None), x_project_id: Optional[str] = Header(default=None)):
    def operation():
        if not output_policy.project_runs_enabled():
            raise GraphValidationError("project_execution_disabled")
        proj, drawing, before = _output_scope(tenant, project_id, drawing_id,
            x_org_id, x_project_id, input_version_id)
        try:
            after = UUID(compare_version_id)
        except ValueError:
            raise GraphValidationError("SIP_R6_INVALID_REQUEST") from None
        if cable_offset is not None and not re.fullmatch(r"[0-9]{1,10}", cable_offset):
            raise GraphValidationError("SIP_R6_INVALID_REQUEST")
        if before_artifact_id is None and after_artifact_id is None and cable_offset is not None:
            result = schedule_compare.compare_saved_cable_layouts(
                tenant, proj, drawing, before, after, int(cable_offset))
            return _bounded_comparison_response(result)
        if before_artifact_id is None or after_artifact_id is None:
            raise GraphValidationError("SIP_R6_INVALID_REQUEST")
        result = schedule_compare.compare_saved_schedules(
            tenant, proj, drawing, before_version_id=before, after_version_id=after,
            before_artifact_id=before_artifact_id, after_artifact_id=after_artifact_id,
            cable_offset=None if cable_offset is None else int(cable_offset))
        return _bounded_comparison_response(result)
    return _output_dispatch(operation)


async def _project_solaredge_body(request, *, report):
    if not output_policy.project_runs_enabled():
        raise GraphValidationError("project_execution_disabled")
    media = "application/json" if report else "application/pdf"
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != media:
        raise GraphValidationError("REPORT_MEDIA_TYPE_REFUSED" if report else "IMPORT_MEDIA_TYPE_REFUSED")
    maximum = (project_solaredge.reports.MAX_REPORT_REQUEST_BYTES if report
               else project_solaredge.sources.MAX_IMPORT_PDF_BYTES)
    too_large = "REPORT_REQUEST_TOO_LARGE" if report else "IMPORT_PDF_TOO_LARGE"
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > maximum:
            raise GraphValidationError(too_large)
        raw.extend(chunk)
    if not report:
        return bytes(raw)
    try:
        return json.loads(bytes(raw).decode("utf-8"), object_pairs_hook=service._object_pairs,
            parse_constant=service._nonfinite, parse_float=service._json_float)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise GraphValidationError("REPORT_REQUEST_INVALID") from None


async def _project_solaredge_request(request, tenant, project_id, drawing_id,
                                    input_version_id, org_header, project_header, *, report):
    try:
        proj, drawing, version = _output_scope(tenant, project_id, drawing_id,
            org_header, project_header, input_version_id)
        body = await _project_solaredge_body(request, report=report)
    except (GraphValidationError, service.ProjectContextError) as exc:
        def refused():
            raise exc
        # The exception variable is cleared after the except suite.
        return _output_dispatch(refused)
    operation = project_solaredge.build_report if report else project_solaredge.import_source
    return await run_in_threadpool(_output_dispatch,
        lambda: operation(tenant, proj, drawing, version, body))


@router.post("/api/projects/{project_id}/drawings/{drawing_id}/versions/{input_version_id}/imports/solaredge-pdf")
async def project_solaredge_source_route(project_id: str, drawing_id: str, input_version_id: str,
        request: Request, tenant=Depends(deps.require_active_tenant),
        x_org_id: Optional[str] = Header(default=None), x_project_id: Optional[str] = Header(default=None)):
    return await _project_solaredge_request(request, tenant, project_id, drawing_id,
        input_version_id, x_org_id, x_project_id, report=False)


@router.post("/api/projects/{project_id}/drawings/{drawing_id}/versions/{input_version_id}/imports/solaredge-pdf/report")
async def project_solaredge_report_route(project_id: str, drawing_id: str, input_version_id: str,
        request: Request, tenant=Depends(deps.require_active_tenant),
        x_org_id: Optional[str] = Header(default=None), x_project_id: Optional[str] = Header(default=None)):
    return await _project_solaredge_request(request, tenant, project_id, drawing_id,
        input_version_id, x_org_id, x_project_id, report=True)


def _single_byte_range(value: str, size: int) -> Optional[tuple[int, int]]:
    """Return a half-open slice. Empty slices are unsatisfiable. Ignore malformed ranges."""
    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", value.strip(), re.IGNORECASE)
    if not match or not any(match.groups()):
        return None
    first, last = match.groups()
    # Compare normalized decimal strings before conversion. HTTP positions may exceed int limits.
    def decimal_key(digits):
        normalized = digits.lstrip("0") or "0"
        return len(normalized), normalized

    def bounded(digits):
        return size if decimal_key(digits) >= decimal_key(str(size)) else int(decimal_key(digits)[1])

    if not first:
        return size - bounded(last), size
    if last and decimal_key(last) < decimal_key(first):
        return None
    start = bounded(first)
    stop = min(size, bounded(last) + 1) if last else size
    return start, stop


@router.get("/api/projects/{project_id}/drawings/{drawing_id}/solar-artifacts/{artifact_id}")
def solar_artifact_route(project_id: str, drawing_id: str, artifact_id: str, current: str = "false",
                         tenant=Depends(deps.require_active_tenant),
                         x_org_id: Optional[str] = Header(default=None),
                         x_project_id: Optional[str] = Header(default=None),
                         if_none_match: Optional[str] = Header(default=None),
                         byte_range: Annotated[Optional[str], Header(alias="Range")] = None,
                         if_range: Annotated[Optional[str], Header()] = None):
    def operation():
        if not output_policy.project_runs_enabled():
            raise GraphValidationError("project_execution_disabled")
        proj, drawing, _version = _output_scope(tenant, project_id, drawing_id, x_org_id, x_project_id)
        if current not in ("true", "false"):
            raise GraphValidationError("SIP_R6_INVALID_REQUEST")
        meta, content = output_artifacts.read_project_artifact(
            tenant, proj, drawing, artifact_id, current=current == "true")
        etag = '"' + meta["content_sha256"] + '"'
        headers = {**_NO_STORE, "ETag": etag, "X-Leaf-Artifact-Id": meta["artifact_id"],
            "X-Content-Type-Options": "nosniff", "Accept-Ranges": "bytes",
            "Content-Disposition": 'attachment; filename="' + meta["filename"] + '"'}
        if if_none_match is not None and any(value.strip() in (etag, "W/" + etag, "*")
                                            for value in if_none_match.split(",")):
            return Response(content=b"", status_code=304, headers=headers)
        if byte_range and (if_range is None or if_range.strip() == etag):
            size = len(content)
            interval = _single_byte_range(byte_range, size)
            if interval is not None:
                start, stop = interval
                if start == stop:
                    headers["Content-Range"] = f"bytes */{size}"
                    return Response(status_code=416, headers=headers)
                headers["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
                return Response(content=content[start:stop], status_code=206,
                                media_type=meta["media_type"], headers=headers)
        return Response(content=content, media_type=meta["media_type"], headers=headers)
    return _output_dispatch(operation)


from routers.project_estimates import router as estimate_router
router.include_router(estimate_router)
