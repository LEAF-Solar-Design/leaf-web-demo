"""GET/POST /api/capabilities — capability catalog (CONTRACT-ADDENDUM section 9).

Internal/QA tools are filtered SERVER-SIDE by default. X-Internal-Role: qa
requests the projection, but the existing X-Ops-Secret credential authorizes it.
"""
from __future__ import annotations

import os
import json
import math
import sys
from copy import deepcopy
from typing import Annotated, Any, Dict, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

import catalog
import converse_registry
import customization_service
import deps
from workspace_integrations_flag import workspace_integrations_enabled
import investor_demo
import mcp_tool_projection
import product_capability_availability as availability
import solar_project_admission
from envelopes import ErrorCode, error_obj, error_response, with_envelope_fields
from routers import jobs as jobs_router
from routers import ops as ops_router
from routers import platform_customize as platform_customize_router

router = APIRouter()

# The request headers the project run path forwards, spelled once.
_Header = Annotated[Optional[str], Header()]


def _project_json(text):
    """Use the same strict JSON decoder for query requests and POST bodies."""
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError()
            result[key] = value
        return result
    def finite(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError()
        return number
    def invalid(value):
        raise ValueError()
    return json.loads(text, object_pairs_hook=pairs, parse_float=finite, parse_constant=invalid)


def _project_requests(text, names, drawing_id):
    """Validate exact requests from a bounded query string or decoded POST body."""
    if text is None:
        return {}
    if isinstance(text, dict):
        requests = text
    else:
        if len(text.encode("utf-8")) > 262144:
            raise ValueError()
        requests = _project_json(text)
    if not isinstance(requests, dict):
        raise ValueError()
    for name, entry in requests.items():
        required = {"params", "catalog_digest", "idempotency_key"}
        extra = {"solar-solve-proposal": "solve_context",
                 "solar-commit-solve": "proposal_job_id"}.get(name)
        if (name not in names or not isinstance(entry, dict)
                or not required <= set(entry)
                or set(entry) - required - ({extra} if extra else set())
                or not isinstance(entry["params"], dict)
                or not isinstance(entry["catalog_digest"], str)
                or not isinstance(entry["idempotency_key"], str)):
            raise ValueError()
        if "solve_context" in entry:
            if not isinstance(entry["solve_context"], dict):
                raise ValueError()
            jobs_router.SolveContext.model_validate(entry["solve_context"])
        if "proposal_job_id" in entry:
            value = entry["proposal_job_id"]
            if not isinstance(value, str) or str(UUID(value)) != value:
                raise ValueError()
        params = deepcopy(entry["params"])
        if "drawing_id" in params and drawing_id is not None and params["drawing_id"] != drawing_id:
            raise ValueError()
        if "drawing_id" not in params:
            params["drawing_id"] = drawing_id
        entry["params"] = params
    return requests


def _catalog_error(exc: customization_service.CustomizationServiceError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=with_envelope_fields({
        "error": error_obj(
            ErrorCode.INTERNAL,
            "The catalog authority is temporarily unavailable.",
            retryable=exc.status_code >= 500,
        ),
        "reason_code": exc.code,
    }))


def _project_requests_error() -> JSONResponse:
    return error_response(ErrorCode.BAD_PARAMS,
        "project_runs must contain valid project admission requests",
        retryable=False, status_code=400)


@router.get("/api/capabilities")
def capabilities(x_internal_role: Optional[str] = Header(default=None),
                 x_ops_secret: Optional[str] = Header(default=None),
                 tenant=Depends(deps.require_tenant),
                 drawing_id: Optional[str] = None,
                 project_id: Optional[str] = None,
                 drawing_version: str = "head",
                 input_version_id: Optional[str] = None,
                 project_runs: Optional[str] = None,
                 x_org_id: _Header = None,
                 x_project_id: _Header = None,
                 authorization: _Header = None,
                 x_checkout_capability: _Header = None) -> Any:
    if investor_demo.is_investor_context(tenant):
        tools = [deps.catalog_tool_view(tool) for tool in deps.shared_tools()]
        families = catalog.build_catalog(tools, include_internal=False)
        for family in families:
            for row in family["capabilities"]:
                row["availability"] = {
                    "entitled": False, "engine_ready": False, "runnable": False,
                    "refusal_reasons": ["entitlement_required"],
                }
        return with_envelope_fields({"families": families, "cad_engine": cad_engine_selector()})
    return _capabilities(
        x_internal_role=x_internal_role, x_ops_secret=x_ops_secret, tenant=tenant,
        drawing_id=drawing_id, project_id=project_id, drawing_version=drawing_version,
        input_version_id=input_version_id, project_runs=project_runs, x_org_id=x_org_id,
        x_project_id=x_project_id, authorization=authorization,
        x_checkout_capability=x_checkout_capability)


@router.post("/api/capabilities")
async def submit_capabilities(request: Request,
                              x_internal_role: Optional[str] = Header(default=None),
                              x_ops_secret: Optional[str] = Header(default=None),
                              tenant=Depends(deps.require_tenant),
                              drawing_id: Optional[str] = None,
                              project_id: Optional[str] = None,
                              drawing_version: str = "head",
                              input_version_id: Optional[str] = None,
                              x_org_id: _Header = None,
                              x_project_id: _Header = None,
                              authorization: _Header = None,
                              x_checkout_capability: _Header = None) -> Any:
    body = bytearray()
    async for chunk in request.stream():
        # Retain at most the limit plus one byte, and never consume another
        # chunk after an oversized body is established.
        body.extend(chunk[:262145 - len(body)])
        if len(body) > 262144:
            return _project_requests_error()
    try:
        payload = _project_json(body.decode("utf-8"))
        if (not isinstance(payload, dict) or set(payload) != {"project_runs"}
                or not isinstance(payload["project_runs"], dict)):
            raise ValueError()
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return _project_requests_error()
    return await run_in_threadpool(
        _capabilities,
        x_internal_role=x_internal_role, x_ops_secret=x_ops_secret, tenant=tenant,
        drawing_id=drawing_id, project_id=project_id, drawing_version=drawing_version,
        input_version_id=input_version_id, project_runs=payload["project_runs"],
        x_org_id=x_org_id, x_project_id=x_project_id, authorization=authorization,
        x_checkout_capability=x_checkout_capability)


def _capabilities(x_internal_role, x_ops_secret, tenant, drawing_id, project_id,
                  drawing_version, input_version_id, project_runs, x_org_id,
                  x_project_id, authorization, x_checkout_capability) -> Any:
    """Capability catalog, TENANT-SCOPED for the folded portion (wave 4): globals for
    everyone, only the requesting tenant's OWN repo tools folded in."""
    include_internal = (x_internal_role or "").strip().lower() == "qa"
    if include_internal:
        denial = ops_router._require_ops(x_ops_secret)
        if denial is not None:
            return denial
    try:
        provenance_resolver = getattr(deps, "effective_tools_with_provenance", None)
        operator_owned_engine_source = getattr(
            deps, "TOOL_SOURCE_OPERATOR_OWNED_ENGINE", None
        )
        effective_rows = None
        if (
            callable(provenance_resolver)
            and operator_owned_engine_source == "operator_owned_engine"
        ):
            try:
                effective_rows = provenance_resolver(str(tenant))
            except (deps.ToolCatalogProvenanceError,
                    deps.ToolCatalogCollisionError) as exc:
                # Provenance could not be established, so live APS FAILS CLOSED
                # (None sources below) while the catalog itself stays available
                # through the same forgiving read this route has always served.
                print(
                    f"[leaf-catalog] diagnostic_code=catalog_provenance_unavailable "
                    f"exception_type={type(exc).__name__}",
                    file=sys.stderr, flush=True,
                )
        if effective_rows is not None:
            raw_tools = [tool for tool, _source in effective_rows]
            tool_sources = [source for _tool, source in effective_rows]
        else:
            # Compatibility with a base that predates provenance, and the
            # fail-closed degrade above, both read the ordinary catalog once;
            # None sources disable live APS.
            raw_tools = deps.all_tools(str(tenant))
            tool_sources = [None] * len(raw_tools)
        # Standardization slice 8c: tools projected from this tenant's OWN
        # connected MCP servers (server/mcp_tool_projection.py), behind the
        # same tenant binding every other folded row above uses. Always empty
        # today (projecting an upstream tool list is a later slice), so this
        # fans in nothing and changes no response byte for any tenant.
        mcp_tools = mcp_tool_projection.projected_tools(str(tenant))
        raw_tools = raw_tools + mcp_tools
        tool_sources = tool_sources + [None] * len(mcp_tools)
        pin = (
            customization_service.effective_catalog_pin(str(tenant))
            or deps.base_catalog_pin(raw_tools)
        )
    except customization_service.CustomizationServiceError as exc:
        return _catalog_error(exc)
    tools = []
    for tool in raw_tools:
        view = deps.catalog_tool_view(tool)
        view.update(pin)
        tools.append(view)
    trusted_live_catalog_digests = {
        deps.catalog_tool_digest(tool)
        for tool in deps.load_engine_registry_tools()
        if tool.get("aps_live") is True
    }
    tools = catalog.apply_live_aps_runtime_authority(
        tools,
        aps_live_enabled=deps.APS_LIVE,
        trusted_live_catalog_digests=trusted_live_catalog_digests,
        tool_sources=tool_sources,
        operator_owned_engine_source=operator_owned_engine_source,
    )
    families = catalog.build_catalog(tools, include_internal=include_internal)
    selected_project = project_id if isinstance(project_id, str) else (
        x_project_id if isinstance(x_project_id, str) else None)
    if solar_project_admission.project_runs_enabled() and selected_project is not None:
        if (isinstance(project_id, str) and isinstance(x_project_id, str)
                and project_id != x_project_id):
            return error_response(ErrorCode.BAD_PARAMS, "project_id must match X-Project-Id",
                                  retryable=False, status_code=400)
        if drawing_version != "head":
            return error_response(ErrorCode.BAD_PARAMS,
                "drawing_version applies only to legacy versioned drawings",
                retryable=False, status_code=400)
        raw_by_name = {tool.get("name"): tool for tool in raw_tools}
        source_by_name = {t.get("name"): s for t, s in zip(raw_tools, tool_sources)}
        names = {row.get("name") for family in families
                 for row in family.get("capabilities") or []
                 if row.get("name") in availability.SOLAR_CAPABILITIES}
        # Takeoff uses the synchronous exact-version read lane, never worker admission.
        names.discard("solar-takeoff")
        names.discard("solar-assignment-report")
        try:
            requests = _project_requests(project_runs, names, drawing_id)
        except (ValueError, TypeError, UnicodeError, RecursionError):
            return _project_requests_error()
        states = {}
        for family in families:
            for row in family.get("capabilities") or []:
                name = row.get("name")
                if name not in names:
                    continue
                if name not in states:
                    tool = raw_by_name.get(name, {})
                    if name == "solar-solaredge-tracking-read":
                        from solar_project_solaredge import tracking_read_catalog_availability
                        states[name] = tracking_read_catalog_availability(
                            tool, tenant, input_version_id)
                        row["availability"] = deepcopy(states[name])
                        continue
                    state = solar_project_admission.project_catalog_availability(tool, enabled=True)
                    entry = requests.get(name)
                    if entry is not None and state["engine_ready"]:
                        # An absent version uses an empty pin so policy returns its UUID refusal.
                        req = jobs_router.RunRequest(tool=name, params=entry["params"],
                            dwg=input_version_id or "", catalog_digest=entry["catalog_digest"],
                            **{key: entry[key] for key in ("solve_context", "proposal_job_id")
                               if key in entry})
                        response = jobs_router._project_solar_admission(
                            tool, tenant, req, x_org_id, selected_project, authorization,
                            x_checkout_capability, idempotency_key=entry["idempotency_key"], preview=True)
                        if jobs_router.is_demo_context(tenant):
                            body = json.loads(response.body)
                            reason = (body.get("error") or {}).get("reason_code")
                            if reason in {"demo_actor_refused", "SIP_R1_STORE_UNAVAILABLE"}:
                                return response
                        state = solar_project_admission.project_catalog_availability(tool, enabled=True,
                            admission={"status_code": response.status_code,
                                       "content": json.loads(response.body)})
                    states[name] = state
                row["availability"] = deepcopy(states[name])
        # Non-Solar tools in a project: a generic drawing read joins the existing project
        # read executor, pinned to this exact canonical version; anything else is typed
        # unavailable because no project executor exists for it.
        try:
            exact_version = input_version_id is not None and bool(UUID(str(input_version_id)))
        except (ValueError, TypeError, AttributeError):
            exact_version = False
        drawing_states = {}
        for family in families:
            for row in family.get("capabilities") or []:
                name = row.get("name")
                if name in names or not isinstance(name, str):
                    continue
                if name not in drawing_states:
                    tool = raw_by_name.get(name, {})
                    if name == "solar-assignment-report":
                        import solar_project_read
                        state = solar_project_read.assignment_report_catalog_availability(
                            tool, tenant, project_id=selected_project, drawing_id=drawing_id,
                            input_version_id=input_version_id)
                        drawing_states[name] = state
                        row["availability"] = deepcopy(state)
                        continue
                    if name == "solar-takeoff":
                        import solar_project_read
                        trusted = False
                        try:
                            solar_project_read._trusted(tenant, name, deps.catalog_tool_digest(tool))
                            trusted = True
                        except (ValueError, TypeError, UnicodeError, RecursionError,
                                solar_project_read.GraphValidationError):
                            pass
                        state = solar_project_admission.project_drawing_tool_availability(
                            tool, tenant, read_tool=trusted, exact_version=exact_version)
                        state["engine_ready"] = state["engine_ready"] and state["entitled"]
                        state["project_read"] = state["project_read"] and state["entitled"]
                        drawing_states[name] = state
                        row["availability"] = deepcopy(state)
                        continue
                    drawing_states[name] = solar_project_admission.project_drawing_tool_availability(
                        tool, tenant, read_tool=jobs_router._is_project_read_tool(tool),
                        exact_version=exact_version,
                        write_tool=jobs_router._is_project_write_tool(
                            tool, tenant, source_by_name.get(name)))
                row["availability"] = deepcopy(drawing_states[name])
    else:
        families = availability.annotate_w1_availability(
            families, tenant, drawing_id,
            project_id=project_id,
            version=drawing_version,
        )
    return with_envelope_fields({
        "families": families,
        "workspace_integrations_enabled": workspace_integrations_enabled(),
        "cad_engine": cad_engine_selector(),
    })


# ---------------------------------------------------------------------------
# Card F-4: the TRUTHFUL CAD-engine selector. The program shipped for months
# with the terminal receipt "no CAD engine is enabled and the contract
# exposes no selector" — this block is that receipt's supersession point.
# Truthful BOTH ways: flag off => enabled:false and NO engine named; flag on
# => the engine, its exact rev pin, and its license posture, plus the NOTICE
# line the license review's binding condition 1 requires on the product's
# attributions surface (the web renders this text from here AT RUNTIME —
# the client tree may not name the engine, per the license fence).
# ---------------------------------------------------------------------------

FLAG_CAD_EDIT = "LEAF_CAD_EDIT_ENABLED"

# The exact consumed revision. MUST match vendor/acadrust-worker/Cargo.toml's
# rev pin; test_engine_selector.py locks the two together so a re-pin cannot
# leave this selector lying.
CAD_ENGINE_REVISION = "18500466e7e4392ef830fdc59cede75fa3794f2b"

CAD_ENGINE_NOTICE = (
    "This product includes acadrust (https://github.com/hakanaktt/acadrust), "
    "licensed under the Mozilla Public License 2.0. Source for the exact "
    "revision used is available at the upstream repository."
)


def cad_edit_enabled() -> bool:
    """Server-side cad_edit config rail; truthy values are 1, true, yes, on."""
    return os.environ.get(FLAG_CAD_EDIT, "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def cad_engine_selector() -> Dict[str, Any]:
    if not cad_edit_enabled():
        return {"enabled": False, "engine": None}
    return {
        "enabled": True,
        "engine": "acadrust",
        "revision": CAD_ENGINE_REVISION,
        "license": "MPL-2.0",
        "isolation": "wasm worker behind the license-fenced boundary",
        "notice": CAD_ENGINE_NOTICE,
        # W4g-1: the route the browser engine opens the console's own head
        # from. Named here so a client can say "engine reach is off on this
        # deployment" honestly instead of probing for a 404.
        "reach": {"route": "/api/drawings/{drawing_id}/dxf", "version_query": "version"},
    }


@router.get("/api/surface-config")
def surface_config(fresh: bool = False, tenant=Depends(deps.require_tenant)) -> Any:
    """GET /api/surface-config — the tenant's surface-config overlay
    (standardization slice 7b), through the SAME per-tenant fold
    `/api/capabilities` uses.

    Returns `{surfaces: <overlay>}` where `<overlay>` is EXACTLY what
    `deps.effective_surface_config` returns: the validated overlay only,
    never a server-side copy of the productSurfaces.js defaults (the web
    owns that merge). `{surfaces: {}}` covers both "no file" and "file
    failed to validate" — the fold fails closed either way, never a 500.
    `source` is present only when the tenant's repo resolves and its file
    exists, so the web's provenance chip has no digest/timestamp to show
    for a tenant with no overlay at all.
    """
    if fresh:
        deps._surface_config_cache.pop(str(tenant), None)
    overlay = deps.effective_surface_config(str(tenant))
    payload: Dict[str, Any] = {"surfaces": overlay}
    source = deps.surface_config_source(str(tenant))
    if source is not None:
        payload["source"] = source
    return with_envelope_fields(payload)


@router.post("/api/surface-config")
async def submit_surface_config(request: Request, tenant=Depends(deps.require_tenant)) -> Any:
    admitted = platform_customize_router._gate(tenant)
    if isinstance(admitted, JSONResponse):
        return admitted
    body = bytearray()
    # This stream bound (256 KiB) is looser than the vendored fold's file cap
    # (64 KiB, deps.MAX_SURFACE_CONFIG_BYTES): a body between the two sizes
    # passes this check, gets parsed as JSON, and is only then refused with
    # 413 by deps.submit_surface_config against the tighter vendored limit.
    async for chunk in request.stream():
        if len(body) + len(chunk) > 256 * 1024:
            raise HTTPException(status_code=413, detail="Surface config request exceeds 262144 bytes")
        body.extend(chunk)
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid surface config JSON") from exc
    if not isinstance(payload, dict) or set(payload) != {"overlay"}:
        raise HTTPException(status_code=400, detail="Expected a surface config overlay")
    return await run_in_threadpool(deps.submit_surface_config, admitted[0], payload["overlay"])


@router.get("/api/converse/registry")
def converse_registry_route(tenant=Depends(deps.require_tenant)) -> Any:
    """The composer's `/` picker: commands + skills + tools in one catalog.

    Tenant-scoped through the SAME `deps.all_tools(tenant)` the capability
    catalog uses, so the picker can never offer a tool the tenant does not
    have. A catalog outage degrades to commands only rather than failing the
    whole menu — the composer stays usable, and `/stop` in particular must keep
    working when the catalog is down.
    """
    try:
        # SAME internal/QA filtering /api/capabilities applies. deps.all_tools
        # is unfiltered; without this the picker would offer internal and QA
        # tools to ordinary tenants, which the capability catalog has always
        # withheld server-side.
        tools = catalog.filter_internal(deps.all_tools(str(tenant)))
    except customization_service.CustomizationServiceError:
        tools = []
    except Exception as exc:  # noqa: BLE001 — the picker is not worth a 500
        # Degrade to commands-only, but never SILENTLY: an unexpected failure
        # here is a defect, and a quiet empty catalog looks identical to a
        # tenant who simply has no tools.
        print(f"[leaf-registry] diagnostic_code=tool_catalog_unavailable exception_type={type(exc).__name__}",
              file=sys.stderr, flush=True)
        tools = []
    # Skills stay empty until the curated per-tier bundle ships (build plan
    # Wave 0); the shape is already correct so the client needs no change then.
    registry = converse_registry.build_registry(tools=tools, skills=())
    return with_envelope_fields(registry)
