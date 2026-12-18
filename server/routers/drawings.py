"""Versioned drawing endpoints (M2 write loop) — this session's router.

    GET    /api/drawings/{drawing_id}/intake?version=head|<n>
           -> {intake, version, head, latest}   (envelope-wrapped per §10)
    POST   /api/drawings/{drawing_id}/undo   -> {version, head, latest, intake}
    POST   /api/drawings/{drawing_id}/redo   -> {version, head, latest, intake}
    GET    /api/drawings/{drawing_id}/versions -> full version chain + checkout
    POST   /api/drawings/{drawing_id}/checkout {holder?, ttl_s?}
           -> take the single-writer lock (409 not-acquired if held by another)
    DELETE /api/drawings/{drawing_id}/checkout?holder=<h>
           -> release the lock (403 if the caller is not the holder)

undo repoints head to its parent (objects are never deleted); redo re-advances
head toward `latest` along the parent chain. A successful `drawing.write` tool run
(via POST /api/run) creates the versions these endpoints serve, and stamps
`result.new_version = {drawing_id, version, parent}` into its §3 envelope.

The store backend is chosen by APS_LIVE (deps.APS_LIVE): local FilesystemBackend
offline (no credential), OSSBackend live. Serving the reads directly here (v1)
keeps the credential OUT of the app process at APS_LIVE=0 — the tested condition;
promoting the live reads through the broker for strict isolation at APS_LIVE=1 is
a documented follow-up (CONTRACT-ADDENDUM §11).
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import logging
import os
import re
import threading
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Literal, Optional, Tuple

import requests
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from pydantic import AwareDatetime, BaseModel, Field, StrictInt, ValidationError
from starlette.concurrency import run_in_threadpool

import checkout_capability
import deps
import entitlements
import guest_uploads
import jobs
import solar_artifacts
import solar_combiner_intake_import
import solar_design_graph
import solar_import_sources
import solar_landxml_import
import solar_physical_state
import solar_solaredge_report
import write_loop
from envelopes import ErrorCode, err_envelope, error_obj, error_response, with_envelope_fields
from text_match import text_matches

router = APIRouter()
LOGGER = logging.getLogger(__name__)
SUMMARY_LAYER_CAP = 50

_HOST_ORIGINS = {
    "autocad": ("autocad-palette", "autocad_publish", "published from AutoCAD through the Leaf palette"),
    "archicad": ("archicad-companion", "archicad_publish", "published from Archicad through the Leaf companion"),
    "revit": ("revit-addin", "revit_publish", "published from Revit through the Leaf add-in"),
}
_HOST_PUBLISH_SOURCES = {tool: source for tool, source, _ in _HOST_ORIGINS.values()}

# Serializes restore commits in this process (see restore_version): the legacy
# filesystem authority accepts any parent_version, so two racing restores
# would fork the chain without it.
_RESTORE_LOCK = threading.Lock()
CACHED_DEMO_DRAWING_ID = "rooftop_demo"


@dataclass(frozen=True)
class RestoredDrawingVersion:
    """The committed restore version and the state needed by route callers."""

    version: int
    parent_version: int
    restored_head_readable: bool
    # The restored source version's authored-tool receipt digest, carried
    # forward because the new head's BYTES are that version's bytes verbatim
    # (`source_bytes` is copied, not re-planned). Attributing them to the tool
    # whose receipt produced them is a fact about the payload, not a guess
    # about the restore. `None` whenever the source carried none.
    source_ref: Optional[str] = None
    # None when the selected version has no bound edited DXF to preserve.
    restored_edited_source: Optional[bool] = None


class RestoreSourceUnavailable(Exception):
    """The requested immutable source version is absent."""


class RestoreSourceUnreadable(Exception):
    """The requested source cannot safely become a readable new head."""


class RestoreDrawingUnavailable(Exception):
    """The drawing disappeared or became malformed before commit."""


class RestoreCommitRejected(Exception):
    """The store rejected the restore before it committed."""


class RestoreMutationsDisabled(Exception):
    """The drawing-mutation gate refused the restore commit.

    ``reason`` is the ``write_loop`` reason code the guard yielded, so a route
    reporting it names the precondition from the guard's own read."""

    def __init__(self, reason: Optional[str] = None):
        super().__init__(reason or write_loop.MUTATION_REFUSED_UNATTRIBUTED)
        self.reason = reason


class RestoreCheckoutDenied(Exception):
    """The store refused the restore under its checkout fence."""


def _mutation_refused(reason: Optional[str], *, surface: str) -> JSONResponse:
    """The one 503 for a closed authored-lane mutation gate on this router.

    Names its precondition in ``error.reason_code`` and in this module's log.
    Status, error code and retryability are what this router always answered.
    """
    write_loop.log_mutation_refused(LOGGER, reason, surface=surface)
    return JSONResponse(
        status_code=503,
        content=write_loop.mutation_refusal_envelope(
            reason, error_code=ErrorCode.INTERNAL),
    )


def _mutation_gate(surface: str) -> Optional[JSONResponse]:
    # ONE read decides and reports.
    refusal = write_loop.drawing_mutations_refusal()
    if refusal is None:
        return None
    return _mutation_refused(refusal, surface=surface)


def _store_checkout_denied():
    """`store.CheckoutDenied` for an `except` clause. da/store.py is imported
    lazily everywhere in this router (it reaches the path only through
    write_loop's sys.path setup), and an except clause needs the class itself."""
    import store

    return store.CheckoutDenied


def _backend(tenant_id: str = ""):
    """Per-tenant store selection (§19): guest tenants read/write the isolated
    guest store; every other tenant keeps the exact pre-§19 default backend."""
    return write_loop.backend_for_tenant(
        str(tenant_id), aps_live=False, da=None,
    )


@router.get("/api/drawings/{drawing_id}/graph")
def get_graph(drawing_id: str, project_id: str, version: str = "head",
              tenant_id: str = Depends(deps.require_active_tenant)):
    import store
    try:
        bundle = store.read_graph_bundle(_backend(str(tenant_id)), str(tenant_id),
                                         drawing_id, version, project_id=project_id)
    except (KeyError, ValueError):
        return error_response(ErrorCode.BAD_PARAMS, "drawing graph unavailable",
                              retryable=False, status_code=404)
    return with_envelope_fields(deps.tenant_echo(
        {"graph": bundle["graph"], "receipt": bundle["receipt"],
         "version": bundle["version"]}, tenant_id))


@router.get("/api/drawings/{drawing_id}/mapping")
def get_mapping(drawing_id: str, project_id: str, version: str = "head",
                tenant_id: str = Depends(deps.require_active_tenant)):
    import store
    try:
        bundle = store.read_graph_bundle(_backend(str(tenant_id)), str(tenant_id),
                                         drawing_id, version, project_id=project_id)
    except (KeyError, ValueError):
        return error_response(ErrorCode.BAD_PARAMS, "drawing mapping unavailable",
                              retryable=False, status_code=404)
    return with_envelope_fields(deps.tenant_echo(
        {"mapping": bundle["mapping"], "version": bundle["version"]}, tenant_id))


@router.get("/api/drawings/{drawing_id}/intake")
def get_intake(drawing_id: str, version: str = "head",
               tenant_id: str = Depends(deps.require_active_tenant)) -> Dict[str, Any]:
    ver: Any = version
    if isinstance(version, str) and version not in ("head", "latest") and version.lstrip("-").isdigit():
        ver = int(version)
    try:
        view = write_loop.intake_view(str(tenant_id), drawing_id, ver, backend=_backend(str(tenant_id)))
    except write_loop.ProofStateUnreadable as exc:
        # The version exists; its cache-proof state is unreachable right now.
        return error_response(ErrorCode.INTERNAL, str(exc), retryable=True,
                              status_code=503)
    except (KeyError, ValueError) as exc:
        return error_response(ErrorCode.BAD_PARAMS, f"drawing/version unavailable: {exc}",
                              retryable=False, status_code=404)
    return with_envelope_fields(deps.tenant_echo(view, tenant_id))


@router.get("/api/drawings/{drawing_id}/dxf")
def get_dxf(drawing_id: str, request: Request, version: str = "head",
            tenant_id: str = Depends(deps.require_active_tenant)) -> Any:
    """W4g-1 (engine reach): the version as ASCII DXF bytes, what the browser
    engine opens so the cockpit's Draw/Modify tools work on the console's own
    drawing instead of a hand-imported file.

    Legs (write_loop.read_dxf, each fail-closed): a browser-edited version's
    own sidecar when it is bound to the payload; the payload intake synthesized
    to DXF (server/intake_dxf.py, the pinned inverse of the intake parser); a
    raw DWG version converted by the caged dwg2dxf and cached digest-bound
    beside it. The answer carries `ETag` (sha256 of the bytes; `If-None-Match`
    answers 304), `X-Leaf-Version`, `X-Leaf-Head` and `X-Leaf-Dxf-Source`
    (which leg). Bounded by the engine's own 16 MB ceiling (413 past it).
    Same tenant gate, id literal and 404 pattern as the intake route."""
    import store  # da/store.py; importable via write_loop's sys.path setup

    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", drawing_id or ""):
        return error_response(ErrorCode.BAD_PARAMS, "malformed drawing id",
                              retryable=False, status_code=400)
    ver: Any = version
    if isinstance(version, str) and version not in ("head", "latest") and version.lstrip("-").isdigit():
        ver = int(version)
    backend = _backend(str(tenant_id))
    try:
        write_loop.ensure_demo_drawing(backend, str(tenant_id), drawing_id)
        v, data, source = write_loop.read_dxf(backend, str(tenant_id), drawing_id, ver)
        head = int(store.load_manifest(backend, str(tenant_id), drawing_id)["head"])
    except write_loop.DxfUnavailable as exc:
        return error_response(getattr(ErrorCode, exc.error_code, ErrorCode.INTERNAL),
                              exc.message, retryable=exc.retryable,
                              status_code=exc.status_code)
    except (KeyError, ValueError) as exc:
        return error_response(ErrorCode.BAD_PARAMS, f"drawing/version unavailable: {exc}",
                              retryable=False, status_code=404)
    etag = '"' + hashlib.sha256(data).hexdigest() + '"'
    headers = {
        "ETag": etag,
        "X-Leaf-Version": str(v),
        "X-Leaf-Head": str(head),
        "X-Leaf-Dxf-Source": source,
        # Private to the tenant's own browser; revalidate on every open (the
        # ETag makes the unchanged case one header round trip).
        "Cache-Control": "private, no-cache",
    }
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    headers["Content-Disposition"] = f'inline; filename="{drawing_id}-v{v}.dxf"'
    return Response(content=data, media_type="application/dxf", headers=headers)


@router.get("/api/drawings/{drawing_id}/versions/{version}/plan")
def get_version_plan(drawing_id: str, version: str,
                     tenant_id: str = Depends(deps.require_active_tenant)) -> Any:
    """Read the exact mutation plan bound to a committed browser-edit version."""
    import store

    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", drawing_id or ""):
        return error_response(ErrorCode.BAD_PARAMS, "malformed drawing id",
                              retryable=False, status_code=400)
    if (len(version) > 8 or not re.fullmatch(r"[0-9]+", version)
            or not 1 <= int(version) <= 99999999):
        return error_response(ErrorCode.BAD_PARAMS, "version must be a positive integer",
                              retryable=False, status_code=400)
    backend = _backend(str(tenant_id))
    try:
        v, _, entry = store.resolve_version_entry(
            backend, str(tenant_id), drawing_id, int(version))
    except (KeyError, ValueError) as exc:
        return error_response(ErrorCode.BAD_PARAMS, f"drawing/version unavailable: {exc}",
                              retryable=False, status_code=404)

    def plan_error(code: str, message: str, status: int) -> JSONResponse:
        error = error_obj(ErrorCode.INTERNAL if status == 500 else ErrorCode.BAD_PARAMS,
                          message, False)
        error["error_code"] = code
        return JSONResponse(status_code=status,
                            content=with_envelope_fields({"error": error}))

    if "plan_sha256" not in entry:
        return plan_error("no_plan", "this version has no stored mutation plan", 404)
    try:
        data = backend.get(store.version_plan_key(str(tenant_id), drawing_id, v))
    except (KeyError, FileNotFoundError):
        return plan_error("no_plan", "this version has no stored mutation plan", 404)
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            return plan_error("no_plan", "this version has no stored mutation plan", 404)
        raise
    import mutation_plan
    if (len(data) > mutation_plan.MAX_PLAN_BYTES
            or hashlib.sha256(data).hexdigest() != entry["plan_sha256"]):
        return plan_error("plan_integrity", "stored mutation plan failed integrity validation", 500)
    try:
        plan_text = data.decode("utf-8")
    except UnicodeError:
        return plan_error("plan_integrity", "stored mutation plan failed integrity validation", 500)
    plan_lines = plan_text.splitlines()
    if not plan_lines or plan_lines[0] not in {
            "LEAF_MUTATION_PLAN|1", "LEAF_MUTATION_PLAN|2", "LEAF_MUTATION_PLAN|3"}:
        return plan_error("plan_integrity", "stored mutation plan failed integrity validation", 500)
    plan_grammar = int(plan_lines[0].rsplit("|", 1)[1])
    plan_kind = ("checkpoint" if len(plan_lines) > 2
                 and plan_lines[1].startswith("BASE_SHA256|")
                 and plan_lines[2] == "CLEARMODEL" else "ops")
    return with_envelope_fields({
        "drawing_id": drawing_id, "version": v,
        "parent_version": entry["parent_version"],
        "plan_sha256": entry["plan_sha256"], "plan_text": plan_text,
        "plan_grammar": plan_grammar, "plan_kind": plan_kind,
        "result_sha256": write_loop.version_content_sha256(
            backend, str(tenant_id), drawing_id, v),
    })


# sf-w2-combiners-intake-producer: the combiner intake import. Every reason the route can answer, as
# (HTTP status, envelope code, retryable). The keys are closed: the 18 codes of
# solar_combiner_intake_import.CODES, its 8 passthrough binding codes, the two route codes (drawing id and
# media type) and the fallback COMBINER_IMPORT_FAILED that any other code collapses to, so a client only
# ever sees a key of this map.
COMBINER_INTAKE_MEDIA_TYPES = frozenset({"application/json"})
COMBINER_INTAKE_IMPORT_REFUSALS = {
    "COMBINER_IMPORT_DRAWING_ID_INVALID": (400, ErrorCode.BAD_PARAMS, False),
    "COMBINER_IMPORT_PROJECT_ID_INVALID": (400, ErrorCode.BAD_PARAMS, False),
    "COMBINER_IMPORT_MEDIA_TYPE_REFUSED": (415, ErrorCode.BAD_PARAMS, False),
    "COMBINER_IMPORT_EMPTY": (400, ErrorCode.BAD_PARAMS, False),
    "COMBINER_IMPORT_TOO_LARGE": (413, ErrorCode.BAD_PARAMS, False),
    "COMBINER_IMPORT_ENCODING_INVALID": (400, ErrorCode.BAD_PARAMS, False),
    "COMBINER_IMPORT_JSON_INVALID": (400, ErrorCode.BAD_PARAMS, False),
    "COMBINER_IMPORT_BODY_INVALID": (400, ErrorCode.BAD_PARAMS, False),
    "COMBINER_INTAKE_INVALID": (400, ErrorCode.BAD_PARAMS, False),
    "COMBINER_OUTLINES_INVALID": (400, ErrorCode.BAD_PARAMS, False),
    "COMBINER_IMPORT_CHECKOUT_DENIED": (403, ErrorCode.BAD_PARAMS, False),
    "COMBINER_IMPORT_DRAWING_NOT_FOUND": (404, ErrorCode.BAD_PARAMS, False),
    "COMBINER_IMPORT_GRAPH_REQUIRED": (409, ErrorCode.BAD_PARAMS, False),
    "COMBINER_IMPORT_GRAPH_NOT_LOCAL": (409, ErrorCode.BAD_PARAMS, False),
    "COMBINER_IMPORT_PROJECT_MISMATCH": (409, ErrorCode.BAD_PARAMS, False),
    "COMBINER_IMPORT_HEAD_MOVED": (409, ErrorCode.BAD_PARAMS, True),
    "COMBINER_L2_MODE_REQUIRED": (409, ErrorCode.BAD_PARAMS, False),
    "COMBINER_EXISTING_L1": (409, ErrorCode.BAD_PARAMS, False),
    "COMBINER_INTAKE_UNITS_MISMATCH": (409, ErrorCode.BAD_PARAMS, False),
    "COMBINER_INTAKE_CONTEXT_MISMATCH": (409, ErrorCode.BAD_PARAMS, False),
    "COMBINER_INTAKE_L2_MISMATCH": (409, ErrorCode.BAD_PARAMS, False),
    "COMBINER_INTAKE_STRING_MISMATCH": (409, ErrorCode.BAD_PARAMS, False),
    "COMBINER_IMPORT_INTAKE_TOO_LARGE": (413, ErrorCode.BAD_PARAMS, False),
    "COMBINER_IMPORT_SOURCE_CORRUPT": (500, ErrorCode.INTERNAL, False),
    "COMBINER_IMPORT_WRITE_REFUSED": (500, ErrorCode.INTERNAL, False),
    "COMBINER_IMPORT_FAILED": (500, ErrorCode.INTERNAL, False),
    "COMBINER_IMPORT_WRITES_DRAINED": (503, ErrorCode.INTERNAL, True),
    "COMBINER_IMPORT_STORE_UNAVAILABLE": (503, ErrorCode.INTERNAL, True),
    "COMBINER_IMPORT_CHECKOUT_UNAVAILABLE": (503, ErrorCode.INTERNAL, True),
}


def _combiner_intake_refused(reason):
    """The envelope for one refusal. A code outside COMBINER_INTAKE_IMPORT_REFUSALS answers
    COMBINER_IMPORT_FAILED, so the reason a client sees is always a key of that map."""
    if reason not in COMBINER_INTAKE_IMPORT_REFUSALS:
        reason = "COMBINER_IMPORT_FAILED"
    status, code, retryable = COMBINER_INTAKE_IMPORT_REFUSALS[reason]
    env = err_envelope(code, reason, retryable=retryable)
    env["error"]["reason_code"] = reason
    return JSONResponse(status_code=status, content=env)


def _import_combiner_intake(tenant_id, drawing_id, data, project_id, capability):
    refusal = solar_combiner_intake_import.CombinerIntakeImportError
    try:
        backend = _backend(str(tenant_id))
    except (RuntimeError, OSError):
        raise refusal("COMBINER_IMPORT_STORE_UNAVAILABLE") from None

    def authorize():
        try:
            return _lock_authorization(drawing_id, tenant_id, backend, capability)
        except checkout_capability.CapabilityRejected:
            raise refusal("COMBINER_IMPORT_CHECKOUT_DENIED") from None
        except checkout_capability.CapabilityUnavailable:
            raise refusal("COMBINER_IMPORT_CHECKOUT_UNAVAILABLE") from None
        except (KeyError, ValueError, OSError):
            raise refusal("COMBINER_IMPORT_STORE_UNAVAILABLE") from None

    return solar_combiner_intake_import.import_combiner_intake(
        backend, str(tenant_id), drawing_id, data, project_id=project_id, authorize=authorize)


@router.post("/api/drawings/{drawing_id}/imports/combiner-intake")
async def import_combiner_intake(drawing_id: str, request: Request, project_id: Optional[str] = None,
                                 tenant=Depends(deps.require_active_tenant),
                                 x_checkout_capability: Optional[str] = Header(default=None)):
    """Store the drawing's recorded combiner intake and panel-group outlines on a new version.

    The body is one JSON object (application/json) with exactly "combiner_intake" (format
    combiner-intake-v1) and "panel_groups" ([{handle, outlines}]), at most
    solar_combiner_intake_import.MAX_IMPORT_BYTES, bounded by Content-Length and again while streaming,
    before anything is decoded. The dump must bind to the head graph. Fails closed: every refusal is a
    key of COMBINER_INTAKE_IMPORT_REFUSALS and writes nothing."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", drawing_id):
        return _combiner_intake_refused("COMBINER_IMPORT_DRAWING_ID_INVALID")
    if (project_id is not None
            and not 1 <= len(project_id) <= solar_combiner_intake_import.MAX_PROJECT_ID_CHARS):
        return _combiner_intake_refused("COMBINER_IMPORT_PROJECT_ID_INVALID")
    tier = entitlements.resolve_tier(tenant)
    try:
        roles, elevated = entitlements.resolve_roles(tenant)
        if not entitlements.entitlements_for(tier, roles, elevated).get("upload", False):
            return entitlements.entitlement_denied_response("upload", tier)
    except entitlements.EntitlementsError:
        return entitlements.policy_unavailable_response("upload", tier)
    if write_loop.drawing_mutations_refusal() is not None:
        return _combiner_intake_refused("COMBINER_IMPORT_WRITES_DRAINED")
    media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media not in COMBINER_INTAKE_MEDIA_TYPES:
        return _combiner_intake_refused("COMBINER_IMPORT_MEDIA_TYPE_REFUSED")
    limit = solar_combiner_intake_import.MAX_IMPORT_BYTES
    length = request.headers.get("content-length", "")
    if re.fullmatch(r"[0-9]+", length):
        stripped = length.lstrip("0")
        if len(stripped) > 12 or int(stripped or "0") > limit:
            return _combiner_intake_refused("COMBINER_IMPORT_TOO_LARGE")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            return _combiner_intake_refused("COMBINER_IMPORT_TOO_LARGE")
        body.extend(chunk)
    try:
        result = await run_in_threadpool(_import_combiner_intake, tenant, drawing_id, bytes(body),
                                         project_id, x_checkout_capability)
    except solar_combiner_intake_import.CombinerIntakeImportError as exc:
        return _combiner_intake_refused(exc.code)
    return JSONResponse(content=with_envelope_fields(result))


# sf-w4-landxml-import-surface: the LandXML terrain upload. Every reason the route can answer, as
# (HTTP status, envelope code, retryable). The keys are closed: the 28 codes of
# solar_landxml_import.CODES, the two route codes (drawing id and media type), the physical state
# and head codes an import can pass through unchanged, and the fallback LANDXML_IMPORT_FAILED that
# any other code collapses to, so a client only ever sees a key of this map.
LANDXML_MEDIA_TYPES = frozenset({"application/xml", "text/xml"})
LANDXML_IMPORT_REFUSALS = {
    "LANDXML_CHECKOUT_DENIED": (403, ErrorCode.BAD_PARAMS, False),
    "LANDXML_CHECKOUT_UNAVAILABLE": (503, ErrorCode.INTERNAL, True),
    "LANDXML_DRAWING_ID_INVALID": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_PROJECT_ID_INVALID": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_DRAWING_UNITS_INVALID": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_CRS_INVALID": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_TARGET_CELLS_INVALID": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_MEDIA_TYPE_REFUSED": (415, ErrorCode.BAD_PARAMS, False),
    "LANDXML_EMPTY": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_TOO_LARGE": (413, ErrorCode.BAD_PARAMS, False),
    "LANDXML_ENCODING_INVALID": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_UNSAFE": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_MALFORMED": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_NOT_LANDXML": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_UNITS_MISSING": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_UNITS_UNSUPPORTED": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_CRS_UNSUPPORTED": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_TOO_MANY_POINTS": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_TOO_FEW_POINTS": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_COORDINATE_OUT_OF_RANGE": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_SOURCE_ID_INVALID": (400, ErrorCode.BAD_PARAMS, False),
    "LANDXML_DRAWING_NOT_FOUND": (404, ErrorCode.BAD_PARAMS, False),
    "LANDXML_SOURCE_NOT_FOUND": (404, ErrorCode.BAD_PARAMS, False),
    "LANDXML_GRAPH_REQUIRED": (409, ErrorCode.BAD_PARAMS, False),
    "LANDXML_PROJECT_MISMATCH": (409, ErrorCode.BAD_PARAMS, False),
    "LANDXML_CRS_MISMATCH": (409, ErrorCode.BAD_PARAMS, False),
    "LANDXML_UNITS_MISMATCH": (409, ErrorCode.BAD_PARAMS, False),
    "LANDXML_SOURCE_KIND_MISMATCH": (409, ErrorCode.BAD_PARAMS, False),
    "LANDXML_RESAMPLE_TOO_LARGE": (422, ErrorCode.BAD_PARAMS, False),
    "LANDXML_WRITES_DRAINED": (503, ErrorCode.INTERNAL, True),
    "LANDXML_STORE_UNAVAILABLE": (503, ErrorCode.INTERNAL, True),
    "LANDXML_SOURCE_CORRUPT": (500, ErrorCode.INTERNAL, False),
    "PHYSICAL_HEAD_CONFLICT": (409, ErrorCode.BAD_PARAMS, True),
    "PHYSICAL_HEAD_LOG_FULL": (409, ErrorCode.BAD_PARAMS, False),
    "PHYSICAL_HEAD_PROJECT_MISMATCH": (409, ErrorCode.BAD_PARAMS, False),
    "PHYSICAL_STATE_PROJECT_MISMATCH": (409, ErrorCode.BAD_PARAMS, False),
    "PHYSICAL_HEAD_WRITES_DRAINED": (503, ErrorCode.INTERNAL, True),
    "PHYSICAL_STATE_WRITES_DRAINED": (503, ErrorCode.INTERNAL, True),
    "PHYSICAL_HEAD_STORE_UNAVAILABLE": (503, ErrorCode.INTERNAL, True),
    "PHYSICAL_STATE_STORE_UNAVAILABLE": (503, ErrorCode.INTERNAL, True),
    "PHYSICAL_HEAD_CORRUPT": (500, ErrorCode.INTERNAL, False),
    "PHYSICAL_HEAD_STORE_UNSAFE": (500, ErrorCode.INTERNAL, False),
    "PHYSICAL_STATE_CORRUPT": (500, ErrorCode.INTERNAL, False),
    "LANDXML_IMPORT_FAILED": (500, ErrorCode.INTERNAL, False),
}


def _landxml_refused(reason):
    """The envelope for one refusal. A code outside LANDXML_IMPORT_REFUSALS answers
    LANDXML_IMPORT_FAILED, so the reason a client sees is always a key of that map."""
    if reason not in LANDXML_IMPORT_REFUSALS:
        reason = "LANDXML_IMPORT_FAILED"
    status, code, retryable = LANDXML_IMPORT_REFUSALS[reason]
    env = err_envelope(code, reason, retryable=retryable)
    env["error"]["reason_code"] = reason
    return JSONResponse(status_code=status, content=env)


def _import_landxml(tenant_id, drawing_id, data, drawing_units, crs, cells, project_id, capability):
    try:
        backend = _backend(str(tenant_id))
    except (RuntimeError, OSError):
        raise solar_landxml_import.LandXmlImportError("LANDXML_STORE_UNAVAILABLE") from None
    try:
        _lock_authorization(drawing_id, tenant_id, backend, capability)
    except checkout_capability.CapabilityRejected:
        raise solar_landxml_import.LandXmlImportError("LANDXML_CHECKOUT_DENIED") from None
    except checkout_capability.CapabilityUnavailable:
        raise solar_landxml_import.LandXmlImportError("LANDXML_CHECKOUT_UNAVAILABLE") from None
    except KeyError:
        pass  # No manifest: preserve the importer's missing drawing refusal.
    except (ValueError, OSError):
        raise solar_landxml_import.LandXmlImportError("LANDXML_STORE_UNAVAILABLE") from None
    return solar_landxml_import.import_landxml_terrain(
        backend, str(tenant_id), drawing_id, data, drawing_units=drawing_units, crs=crs,
        target_cells=cells, project_id=project_id)


@router.post("/api/drawings/{drawing_id}/imports/landxml")
async def import_landxml(drawing_id: str, request: Request, drawing_units: Optional[str] = None,
                         crs: Optional[str] = None, target_cells: Optional[str] = None,
                         project_id: Optional[str] = None,
                         tenant=Depends(deps.require_active_tenant),
                         x_checkout_capability: Optional[str] = Header(default=None)):
    """Store one LandXML source and publish its terrain grid on the drawing's physical head.

    The body is the file's bytes (application/xml or text/xml), at most
    solar_landxml_import.MAX_LANDXML_BYTES, bounded by Content-Length and again while
    streaming, before anything is decoded. drawing_units ("m" or "ft") and crs ("none" or
    "EPSG:n") are required and validated by the intake; target_cells is 2 to 200 (default 30).
    Fails closed: every refusal is a key of LANDXML_IMPORT_REFUSALS and writes nothing."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", drawing_id):
        return _landxml_refused("LANDXML_DRAWING_ID_INVALID")
    if (project_id is not None
            and not 1 <= len(project_id) <= solar_landxml_import.MAX_PROJECT_ID_CHARS):
        return _landxml_refused("LANDXML_PROJECT_ID_INVALID")
    if target_cells is None:
        cells = solar_landxml_import.DEFAULT_TARGET_CELLS
    elif re.fullmatch(r"[0-9]{1,3}", target_cells):
        cells = int(target_cells)
    else:
        return _landxml_refused("LANDXML_TARGET_CELLS_INVALID")
    tier = entitlements.resolve_tier(tenant)
    try:
        roles, elevated = entitlements.resolve_roles(tenant)
        if not entitlements.entitlements_for(tier, roles, elevated).get("upload", False):
            return entitlements.entitlement_denied_response("upload", tier)
    except entitlements.EntitlementsError:
        return entitlements.policy_unavailable_response("upload", tier)
    if write_loop.drawing_mutations_refusal() is not None:
        return _landxml_refused("LANDXML_WRITES_DRAINED")
    media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media not in LANDXML_MEDIA_TYPES:
        return _landxml_refused("LANDXML_MEDIA_TYPE_REFUSED")
    limit = solar_landxml_import.MAX_LANDXML_BYTES
    length = request.headers.get("content-length", "")
    if re.fullmatch(r"[0-9]+", length):
        stripped = length.lstrip("0")
        if len(stripped) > 12 or int(stripped or "0") > limit:
            return _landxml_refused("LANDXML_TOO_LARGE")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            return _landxml_refused("LANDXML_TOO_LARGE")
        body.extend(chunk)
    try:
        result = await run_in_threadpool(_import_landxml, tenant, drawing_id, bytes(body),
                                         drawing_units, crs, cells, project_id, x_checkout_capability)
    except solar_physical_state.PhysicalStateError as exc:
        return _landxml_refused(exc.code)
    return JSONResponse(content=with_envelope_fields(result))


@router.get("/api/drawings/{drawing_id}/artifacts/{artifact_id}")
def get_artifact(drawing_id: str, artifact_id: str, request: Request, current: bool = False,
                 tenant_id: str = Depends(deps.require_active_tenant)) -> Any:
    """Download an immutable tenant-scoped Solar artifact."""
    def refused(reason):
        status, code, retryable = {
            "ARTIFACT_ID_INVALID": (400, ErrorCode.BAD_PARAMS, False),
            "ARTIFACT_NOT_FOUND": (404, ErrorCode.BAD_PARAMS, False),
            "ARTIFACT_STALE": (409, ErrorCode.BAD_PARAMS, False),
            "ARTIFACT_CORRUPT": (500, ErrorCode.INTERNAL, False),
            "ARTIFACT_STORE_UNAVAILABLE": (503, ErrorCode.INTERNAL, True),
        }[reason]
        env = err_envelope(code, reason, retryable=retryable)
        env["error"]["reason_code"] = reason
        return JSONResponse(status_code=status, content=env)

    if (not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", drawing_id or "")
            or not re.fullmatch(r"[0-9a-f]{64}", artifact_id or "")):
        return refused("ARTIFACT_ID_INVALID")
    try:
        backend = _backend(str(tenant_id))
    except (RuntimeError, OSError):
        return refused("ARTIFACT_STORE_UNAVAILABLE")
    try:
        meta, content = solar_artifacts.read_artifact(
            backend, str(tenant_id), drawing_id, artifact_id, require_head=current)
    except solar_artifacts.GraphValidationError as exc:
        return refused(exc.code)
    etag = '"' + meta["content_sha256"] + '"'
    headers = {
        "ETag": etag,
        "X-Leaf-Artifact-Id": artifact_id,
        "X-Leaf-Source-Version": str(meta["source_version"]),
        "Cache-Control": "private, no-cache",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'attachment; filename="{meta["filename"]}"',
    }
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=content, media_type=meta["media_type"], headers=headers)


def _import_solaredge(tenant_id, drawing_id, data, project_id):
    try:
        backend = _backend(tenant_id)
    except (RuntimeError, OSError):
        raise solar_import_sources.ImportSourceError("IMPORT_STORE_UNAVAILABLE") from None
    return solar_import_sources.import_solaredge_source(
        backend, tenant_id, drawing_id, data, project_id=project_id)


@router.post("/api/drawings/{drawing_id}/imports/solaredge-pdf")
async def import_solaredge_pdf(drawing_id: str, request: Request, project_id: Optional[str] = None,
                               tenant=Depends(deps.require_active_tenant)):
    """Attach a bounded immutable SolarEdge source to the current Solar revision."""
    def refused(reason):
        reasons = {
            "IMPORT_DRAWING_ID_INVALID": (400, ErrorCode.BAD_PARAMS, False),
            "IMPORT_PROJECT_ID_INVALID": (400, ErrorCode.BAD_PARAMS, False),
            "IMPORT_MEDIA_TYPE_REFUSED": (415, ErrorCode.BAD_PARAMS, False),
            "IMPORT_PDF_EMPTY": (400, ErrorCode.BAD_PARAMS, False),
            "IMPORT_NOT_A_PDF": (400, ErrorCode.BAD_PARAMS, False),
            "IMPORT_PDF_MALFORMED": (400, ErrorCode.BAD_PARAMS, False),
            "IMPORT_PDF_ENCRYPTED": (400, ErrorCode.BAD_PARAMS, False),
            "IMPORT_PDF_NO_PAGES": (400, ErrorCode.BAD_PARAMS, False),
            "IMPORT_PDF_TOO_MANY_PAGES": (400, ErrorCode.BAD_PARAMS, False),
            "IMPORT_PDF_INSPECTION_TIMEOUT": (422, ErrorCode.BAD_PARAMS, False),
            "IMPORT_PDF_TOO_LARGE": (413, ErrorCode.BAD_PARAMS, False),
            "IMPORT_DRAWING_NOT_FOUND": (404, ErrorCode.BAD_PARAMS, False),
            "IMPORT_GRAPH_REQUIRED": (409, ErrorCode.BAD_PARAMS, False),
            "IMPORT_PROJECT_MISMATCH": (409, ErrorCode.BAD_PARAMS, False),
            "IMPORT_QUOTA_EXCEEDED": (429, ErrorCode.QUOTA_EXCEEDED, False),
            "IMPORT_WRITES_DRAINED": (503, ErrorCode.INTERNAL, True),
            "IMPORT_STORE_UNAVAILABLE": (503, ErrorCode.INTERNAL, True),
            "REPORT_BUSY": (503, ErrorCode.INTERNAL, True),
            "REPORT_PARSE_UNAVAILABLE": (503, ErrorCode.INTERNAL, True),
            "IMPORT_SOURCE_CONFLICT": (500, ErrorCode.INTERNAL, False),
            "IMPORT_SOURCE_INVALID": (500, ErrorCode.INTERNAL, False),
        }
        if reason not in reasons:
            reason = "IMPORT_SOURCE_INVALID"
        status, code, retryable = reasons[reason]
        env = err_envelope(code, reason, retryable=retryable)
        env["error"]["reason_code"] = reason
        return JSONResponse(status_code=status, content=env)

    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", drawing_id):
        return refused("IMPORT_DRAWING_ID_INVALID")
    if project_id is not None and not 1 <= len(project_id) <= 100:
        return refused("IMPORT_PROJECT_ID_INVALID")
    tier = entitlements.resolve_tier(tenant)
    try:
        roles, elevated = entitlements.resolve_roles(tenant)
        if not entitlements.entitlements_for(tier, roles, elevated).get("upload", False):
            return entitlements.entitlement_denied_response("upload", tier)
    except entitlements.EntitlementsError:
        return entitlements.policy_unavailable_response("upload", tier)
    if write_loop.drawing_mutations_refusal() is not None:
        return refused("IMPORT_WRITES_DRAINED")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/pdf":
        return refused("IMPORT_MEDIA_TYPE_REFUSED")
    length = request.headers.get("content-length", "")
    if re.fullmatch(r"[0-9]+", length):
        stripped = length.lstrip("0")
        if len(stripped) > 12 or int(stripped or "0") > solar_import_sources.MAX_IMPORT_PDF_BYTES:
            return refused("IMPORT_PDF_TOO_LARGE")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > solar_import_sources.MAX_IMPORT_PDF_BYTES:
            return refused("IMPORT_PDF_TOO_LARGE")
        body.extend(chunk)
    data = bytes(body)
    try:
        result = await run_in_threadpool(_import_solaredge, str(tenant), drawing_id, data, project_id)
    except solar_import_sources.ImportSourceError as exc:
        return refused(exc.code)
    return JSONResponse(content=with_envelope_fields(result))


import solar_pvcase_sources


def _import_pvcase(tenant_id, drawing_id, data, project_id):
    try:
        backend = _backend(tenant_id)
    except (RuntimeError, OSError):
        raise solar_pvcase_sources.PvcaseSourceError("PVS_STORE_UNAVAILABLE") from None
    return solar_pvcase_sources.import_pvcase_source(
        backend, tenant_id, drawing_id, data, project_id=project_id)


@router.post("/api/drawings/{drawing_id}/imports/pvcase-g33")
async def import_pvcase_g33(drawing_id: str, request: Request, project_id: Optional[str] = None,
                            tenant=Depends(deps.require_active_tenant)):
    """Attach an immutable G33 source to the current graph context."""
    def refused(reason):
        if reason not in solar_pvcase_sources.REFUSALS:
            reason = "PVS_SOURCE_INVALID"
        status, code, retryable = solar_pvcase_sources.REFUSALS[reason]
        env = err_envelope(code, reason, retryable=retryable)
        env["error"]["reason_code"] = reason
        return JSONResponse(status_code=status, content=env)

    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", drawing_id):
        return refused("PVS_DRAWING_ID_INVALID")
    if project_id is not None and not 1 <= len(project_id) <= 100:
        return refused("PVS_PROJECT_ID_INVALID")
    tier = entitlements.resolve_tier(tenant)
    try:
        roles, elevated = entitlements.resolve_roles(tenant)
        if not entitlements.entitlements_for(tier, roles, elevated).get("upload", False):
            return entitlements.entitlement_denied_response("upload", tier)
    except entitlements.EntitlementsError:
        return entitlements.policy_unavailable_response("upload", tier)
    if write_loop.drawing_mutations_refusal() is not None:
        return refused("PVS_WRITES_DRAINED")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return refused("PVS_MEDIA_TYPE_REFUSED")
    length = request.headers.get("content-length", "")
    if re.fullmatch(r"[0-9]+", length):
        stripped = length.lstrip("0")
        if len(stripped) > 12 or int(stripped or "0") > solar_pvcase_sources.MAX_IMPORT_G33_BYTES:
            return refused("PVG_INPUT_BYTES_EXCEEDED")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > solar_pvcase_sources.MAX_IMPORT_G33_BYTES:
            return refused("PVG_INPUT_BYTES_EXCEEDED")
        body.extend(chunk)
    try:
        result = await run_in_threadpool(_import_pvcase, str(tenant), drawing_id, bytes(body), project_id)
    except solar_pvcase_sources.PvcaseSourceError as exc:
        return refused(exc.code)
    except Exception:
        return refused("PVS_SOURCE_INVALID")
    return JSONResponse(content=with_envelope_fields(result))


def _solaredge_pdf_operation(operation, tenant_id, drawing_id, body):
    try:
        backend = _backend(tenant_id)
    except (RuntimeError, OSError):
        raise solar_solaredge_report.SolarEdgeReportError("REPORT_STORE_UNAVAILABLE") from None
    return operation(backend, tenant_id, drawing_id, body)


def _solaredge_report(tenant_id, drawing_id, body):
    return _solaredge_pdf_operation(
        solar_solaredge_report.build_solaredge_report, tenant_id, drawing_id, body)


def _solaredge_schedule_audit(tenant_id, drawing_id, body):
    return _solaredge_pdf_operation(
        solar_solaredge_report.audit_solaredge_schedule, tenant_id, drawing_id, body)


@router.post("/api/drawings/{drawing_id}/imports/solaredge-pdf/report")
async def solaredge_pdf_report(drawing_id: str, request: Request,
                               tenant=Depends(deps.require_active_tenant)):
    """Publish the revision-bound SolarEdge counts and tracking report for a stored source."""
    return await _solaredge_pdf_request(drawing_id, request, tenant, _solaredge_report,
                                       solar_solaredge_report.MAX_REPORT_REQUEST_BYTES, writes=True)


@router.post("/api/drawings/{drawing_id}/imports/solaredge-pdf/schedule-audit")
async def solaredge_pdf_schedule_audit(drawing_id: str, request: Request,
                                       tenant=Depends(deps.require_active_tenant)):
    """Compare ordered page tags on an immutable SolarEdge PDF import source."""
    return await _solaredge_pdf_request(drawing_id, request, tenant, _solaredge_schedule_audit,
                                       solar_solaredge_report.MAX_SCHEDULE_REQUEST_BYTES, writes=False)


async def _solaredge_pdf_request(drawing_id, request, tenant, operation, byte_limit, *, writes):
    def refused(reason):
        reasons = {
            "REPORT_DRAWING_ID_INVALID": (400, ErrorCode.BAD_PARAMS, False),
            "REPORT_REQUEST_INVALID": (400, ErrorCode.BAD_PARAMS, False),
            "IMPORT_SOURCE_ID_INVALID": (400, ErrorCode.BAD_PARAMS, False),
            "REPORT_MEDIA_TYPE_REFUSED": (415, ErrorCode.BAD_PARAMS, False),
            "REPORT_REQUEST_TOO_LARGE": (413, ErrorCode.BAD_PARAMS, False),
            "REPORT_DRAWING_NOT_FOUND": (404, ErrorCode.BAD_PARAMS, False),
            "IMPORT_SOURCE_NOT_FOUND": (404, ErrorCode.BAD_PARAMS, False),
            "REPORT_GRAPH_REQUIRED": (409, ErrorCode.BAD_PARAMS, False),
            "REPORT_PROJECT_MISMATCH": (409, ErrorCode.BAD_PARAMS, False),
            "REPORT_UNITS_UNRESOLVED": (409, ErrorCode.BAD_PARAMS, False),
            "REPORT_FRAMES_REQUIRED": (409, ErrorCode.BAD_PARAMS, False),
            "REPORT_FRAME_EMPTY": (409, ErrorCode.BAD_PARAMS, False),
            "REPORT_PANEL_HANDLE_INVALID": (409, ErrorCode.BAD_PARAMS, False),
            "REPORT_PANEL_HANDLE_DUPLICATE": (409, ErrorCode.BAD_PARAMS, False),
            "REPORT_AMBIGUOUS_MATCH": (409, ErrorCode.BAD_PARAMS, False),
            "REPORT_HANDLE_ALIAS": (409, ErrorCode.BAD_PARAMS, False),
            "IMPORT_SOURCE_KIND_MISMATCH": (409, ErrorCode.BAD_PARAMS, False),
            "IMPORT_PROJECT_MISMATCH": (409, ErrorCode.BAD_PARAMS, False),
            "REPORT_NO_MATCH": (422, ErrorCode.BAD_PARAMS, False),
            "REPORT_BRIDGE_UNRESOLVED": (422, ErrorCode.BAD_PARAMS, False),
            "REPORT_ROW_ANGLE_UNRESOLVED": (422, ErrorCode.BAD_PARAMS, False),
            "REPORT_PDF_UNSUPPORTED": (422, ErrorCode.BAD_PARAMS, False),
            "REPORT_RESOURCE_LIMIT": (422, ErrorCode.BAD_PARAMS, False),
            "REPORT_LIMIT_EXCEEDED": (422, ErrorCode.BAD_PARAMS, False),
            "REPORT_BUSY": (503, ErrorCode.INTERNAL, True),
            "REPORT_PARSE_TIMEOUT": (503, ErrorCode.INTERNAL, True),
            "REPORT_PARSE_UNAVAILABLE": (503, ErrorCode.INTERNAL, True),
            "REPORT_WRITES_DRAINED": (503, ErrorCode.INTERNAL, True),
            "REPORT_STORE_UNAVAILABLE": (503, ErrorCode.INTERNAL, True),
            "IMPORT_STORE_UNAVAILABLE": (503, ErrorCode.INTERNAL, True),
            "REPORT_ARTIFACT_CONFLICT": (500, ErrorCode.INTERNAL, False),
            "REPORT_ARTIFACT_CORRUPT": (500, ErrorCode.INTERNAL, False),
            "REPORT_ARTIFACT_INVALID": (500, ErrorCode.INTERNAL, False),
            "IMPORT_SOURCE_CORRUPT": (500, ErrorCode.INTERNAL, False),
            "IMPORT_SOURCE_INVALID": (500, ErrorCode.INTERNAL, False),
        }
        if reason not in reasons:
            reason = "REPORT_ARTIFACT_INVALID"
        status, code, retryable = reasons[reason]
        env = err_envelope(code, reason, retryable=retryable)
        env["error"]["reason_code"] = reason
        return JSONResponse(status_code=status, content=env)

    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", drawing_id):
        return refused("REPORT_DRAWING_ID_INVALID")
    tier = entitlements.resolve_tier(tenant)
    try:
        roles, elevated = entitlements.resolve_roles(tenant)
        if not entitlements.entitlements_for(tier, roles, elevated).get("run_read", False):
            return entitlements.entitlement_denied_response("run_read", tier)
    except entitlements.EntitlementsError:
        return entitlements.policy_unavailable_response("run_read", tier)
    if writes and write_loop.drawing_mutations_refusal() is not None:
        return refused("REPORT_WRITES_DRAINED")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return refused("REPORT_MEDIA_TYPE_REFUSED")
    length = request.headers.get("content-length", "")
    if re.fullmatch(r"[0-9]+", length):
        stripped = length.lstrip("0")
        if len(stripped) > 12 or int(stripped or "0") > byte_limit:
            return refused("REPORT_REQUEST_TOO_LARGE")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > byte_limit:
            return refused("REPORT_REQUEST_TOO_LARGE")
        raw.extend(chunk)
    try:
        body = json.loads(bytes(raw).decode("utf-8"))
    except (ValueError, RecursionError):
        return refused("REPORT_REQUEST_INVALID")
    try:
        result = await run_in_threadpool(operation, str(tenant), drawing_id, body)
    except solar_solaredge_report.SolarEdgeReportError as exc:
        return refused(exc.code)
    return JSONResponse(content=with_envelope_fields(result))


@router.get("/api/drawings/{drawing_id}/summary")
def get_summary(drawing_id: str, version: str = "head",
                tenant_id: str = Depends(deps.require_active_tenant)) -> Dict[str, Any]:
    """Return a bounded drawing digest for assistant context.

    The intake endpoint remains the lossless geometry surface. This route keeps
    model-facing reads small by returning only version facts, an entity total,
    and the most populated layers.
    """
    ver: Any = version
    if isinstance(version, str) and version not in ("head", "latest") and version.lstrip("-").isdigit():
        ver = int(version)
    if deps.APS_LIVE and drawing_id == CACHED_DEMO_DRAWING_ID:
        # The public demo is the bundled, immutable intake used by the UI and
        # deterministic tools. Keep this read inside the app process so the
        # app never needs the broker-only APS credential just to summarize it.
        if ver not in ("head", "latest", 1):
            return error_response(
                ErrorCode.BAD_PARAMS,
                f"drawing/version unavailable: version {ver!r} does not exist",
                retryable=False,
                status_code=404,
            )
        view = {
            "intake": deps.load_cached_intake(),
            "version": 1,
            "head": 1,
            "latest": 1,
        }
    else:
        try:
            view = write_loop.intake_view(
                str(tenant_id), drawing_id, ver, backend=_backend(str(tenant_id))
            )
        except write_loop.ProofStateUnreadable as exc:
            return error_response(ErrorCode.INTERNAL, str(exc), retryable=True,
                                  status_code=503)
        except (KeyError, ValueError) as exc:
            return error_response(
                ErrorCode.BAD_PARAMS,
                f"drawing/version unavailable: {exc}",
                retryable=False,
                status_code=404,
            )

    import drawing_profile
    intake = view.get("intake") or {}
    layers = drawing_profile.model_layer_counts(intake)
    total = sum(layers.values())
    ranked = sorted(layers.items(), key=lambda item: (-item[1], item[0]))
    layer_rows: list[Dict[str, Any]] = [
        {"name": name, "count": count}
        for name, count in ranked[:SUMMARY_LAYER_CAP]
    ]
    if len(ranked) > SUMMARY_LAYER_CAP:
        layer_rows.append({"more": len(ranked) - SUMMARY_LAYER_CAP})

    summary = {
        "drawing_id": drawing_id,
        "version": view.get("version"),
        "head": view.get("head"),
        "latest": view.get("latest"),
        "entity_total": total,
        "layers": layer_rows,
        "profile": drawing_profile.build_profile(intake),
    }
    return with_envelope_fields(deps.tenant_echo(summary, tenant_id))


def _project_drawing_intake_view(tenant: Any, drawing_id: str, ver: Any) -> Optional[Dict[str, Any]]:
    """Resolve a platform project drawing UUID for direct authenticated callers."""
    import uuid as _uuid

    try:
        drawing_uuid = _uuid.UUID(drawing_id)
    except (ValueError, TypeError):
        return None
    if getattr(tenant, "backedge", False):
        return None
    import platform_link
    import solar_project_context

    binding = platform_link.resolve_caller_binding(tenant)
    if binding is None:
        return None
    org_uuid = binding.platform_tenant_id
    version_uuid: Optional[_uuid.UUID] = None
    if isinstance(ver, str) and ver not in ("head", "latest"):
        try:
            version_uuid = _uuid.UUID(ver)
        except ValueError:
            return None

    def lookup(conn):
        with conn.cursor() as cur:
            if version_uuid is not None:
                cur.execute(
                    "SELECT a.project_id, v.version_id FROM drawing_artifacts a "
                    "JOIN drawing_versions v ON v.org_id = a.org_id "
                    "AND v.project_id = a.project_id AND v.drawing_id = a.drawing_id "
                    "WHERE a.org_id = %s AND a.drawing_id = %s AND v.version_id = %s "
                    "AND a.status = 'active' AND v.deleted_at IS NULL LIMIT 1",
                    (org_uuid, drawing_uuid, version_uuid),
                )
            elif isinstance(ver, int):
                cur.execute(
                    "SELECT a.project_id, v.version_id FROM drawing_artifacts a "
                    "JOIN drawing_versions v ON v.org_id = a.org_id "
                    "AND v.project_id = a.project_id AND v.drawing_id = a.drawing_id "
                    "WHERE a.org_id = %s AND a.drawing_id = %s AND v.seq = %s "
                    "AND a.status = 'active' AND v.deleted_at IS NULL LIMIT 1",
                    (org_uuid, drawing_uuid, ver),
                )
            elif ver in ("head", "latest"):
                cur.execute(
                    "SELECT a.project_id, v.version_id FROM drawing_artifacts a "
                    "JOIN drawing_versions v ON v.org_id = a.org_id "
                    "AND v.project_id = a.project_id AND v.drawing_id = a.drawing_id "
                    "WHERE a.org_id = %s AND a.drawing_id = %s "
                    "AND a.status = 'active' AND v.deleted_at IS NULL "
                    "ORDER BY v.seq DESC, v.created_at DESC LIMIT 1",
                    (org_uuid, drawing_uuid),
                )
            else:
                return None
            return cur.fetchone()

    try:
        row = platform_link.platform_db().run_transaction(lookup, read_only=True)
    except Exception:  # noqa: BLE001 - fail closed to unavailable
        return None
    if row is None:
        return None
    try:
        resolved = solar_project_context.resolve_context(
            tenant,
            _uuid.UUID(str(row["project_id"])),
            _uuid.UUID(str(row["version_id"])),
            drawing_id=drawing_uuid,
            write=False,
        )
    except Exception:  # noqa: BLE001 - fail closed to unavailable
        return None
    return {
        "intake": resolved.intake,
        "version": resolved.binding.version.seq,
        "version_id": str(resolved.binding.input_version_id),
    }


@router.get("/api/drawings/{drawing_id}/inspect")
def inspect_drawing(
    drawing_id: str,
    op: str = "layers",
    q: str = "",
    layer: str = "",
    limit: int = 50,
    version: str = "head",
    tenant_id: str = Depends(deps.require_active_tenant),
) -> Dict[str, Any]:
    """Bounded read-only inspection of layers, blocks, texts, entities, or tables (< 8 KB)."""
    import drawing_profile

    if op not in drawing_profile.VALID_INSPECT_OPS:
        return error_response(
            ErrorCode.BAD_PARAMS,
            f"unsupported inspect op {op!r}; expected one of {sorted(drawing_profile.VALID_INSPECT_OPS)}",
            retryable=False,
            status_code=400,
        )
    ver: Any = version
    if isinstance(version, str) and version not in ("head", "latest") and version.lstrip("-").isdigit():
        ver = int(version)
    if deps.APS_LIVE and drawing_id == CACHED_DEMO_DRAWING_ID:
        if ver not in ("head", "latest", 1):
            return error_response(
                ErrorCode.BAD_PARAMS,
                f"drawing/version unavailable: version {ver!r} does not exist",
                retryable=False,
                status_code=404,
            )
        view = {"intake": deps.load_cached_intake(), "version": 1}
    else:
        try:
            view = write_loop.intake_view(
                str(tenant_id), drawing_id, ver, backend=_backend(str(tenant_id))
            )
        except write_loop.ProofStateUnreadable as exc:
            return error_response(ErrorCode.INTERNAL, str(exc), retryable=True, status_code=503)
        except (KeyError, ValueError) as exc:
            project_view = _project_drawing_intake_view(tenant_id, drawing_id, ver)
            if project_view is None:
                return error_response(
                    ErrorCode.BAD_PARAMS,
                    f"drawing/version unavailable: {exc}",
                    retryable=False,
                    status_code=404,
                )
            view = project_view

    intake = view.get("intake") or {}
    result = drawing_profile.inspect_intake(intake, op=op, q=q, layer=layer, limit=limit)
    result["drawing_id"] = drawing_id
    result["version"] = view.get("version")
    if view.get("version_id") is not None:
        result["version_id"] = view["version_id"]
    return with_envelope_fields(deps.tenant_echo(result, tenant_id))


@router.post("/api/drawings/{drawing_id}/undo")
def undo(drawing_id: str, tenant_id: str = Depends(deps.require_active_tenant),
         x_checkout_capability: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    """Step head back one version.

    SINGLE-WRITER (added with the checkout capability): undo MUTATES the drawing
    every other session reads, so it is gated exactly like publishing a version.
    It was not, and that made it the way around the write check — a caller refused
    at `put_drawing` could still walk the same drawing's head backwards under
    someone else's lease. With no checkout held (the demo's ordinary state) this
    is unchanged; with one held, `X-Checkout-Capability` from the acquire response
    is required.
    """
    blocked = _mutation_gate("drawings.undo")
    if blocked is not None:
        return blocked
    backend = _backend(str(tenant_id))
    try:
        write_loop.ensure_demo_drawing(backend, str(tenant_id), drawing_id)
        holder, fence = _lock_authorization(drawing_id, tenant_id, backend,
                                            x_checkout_capability)
    except (checkout_capability.CapabilityRejected,
            checkout_capability.CapabilityUnavailable) as exc:
        return _denied(exc)
    except (KeyError, ValueError) as exc:
        # 400, not the GET routes' 404: undo/redo have always answered 400 for a
        # malformed or unresolvable drawing id (tests/test_drawings_bootstrap.py),
        # and moving the bootstrap ahead of the lock check must not change that.
        return error_response(ErrorCode.BAD_PARAMS, str(exc), retryable=False,
                              status_code=400)
    try:
        view = write_loop.undo_view(str(tenant_id), drawing_id, backend=backend,
                                    holder=holder, fence=fence)
    except _store_checkout_denied() as exc:
        # The lock changed between the gate above and the store's own check under
        # its row lock. The store is authoritative; report ITS answer.
        return _denied(checkout_capability.CapabilityRejected(str(exc)))
    except write_loop.ProofStateUnreadable as exc:
        # The head repoint COMMITTED; only the response-building intake read
        # failed on transport. NOT retryable: retrying would undo a further
        # version. The client should refresh instead.
        return error_response(
            ErrorCode.INTERNAL,
            f"the undo committed, but the head's intake is temporarily unreadable ({exc}); "
            "refresh instead of retrying",
            retryable=False, status_code=503)
    except (KeyError, ValueError) as exc:
        return error_response(ErrorCode.BAD_PARAMS, str(exc), retryable=False, status_code=400)
    return with_envelope_fields(deps.tenant_echo(view, tenant_id))


@router.post("/api/drawings/{drawing_id}/redo")
def redo(drawing_id: str, tenant_id: str = Depends(deps.require_active_tenant),
         x_checkout_capability: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    """Step head forward one version. Same single-writer gate as `undo` — the two
    are one surface, and a check on only one of them is no check at all."""
    blocked = _mutation_gate("drawings.redo")
    if blocked is not None:
        return blocked
    backend = _backend(str(tenant_id))
    try:
        write_loop.ensure_demo_drawing(backend, str(tenant_id), drawing_id)
        holder, fence = _lock_authorization(drawing_id, tenant_id, backend,
                                            x_checkout_capability)
    except (checkout_capability.CapabilityRejected,
            checkout_capability.CapabilityUnavailable) as exc:
        return _denied(exc)
    except (KeyError, ValueError) as exc:
        # 400 for the same reason `undo` gives it — see the note there.
        return error_response(ErrorCode.BAD_PARAMS, str(exc), retryable=False,
                              status_code=400)
    try:
        view = write_loop.redo_view(str(tenant_id), drawing_id, backend=backend,
                                    holder=holder, fence=fence)
    except _store_checkout_denied() as exc:
        return _denied(checkout_capability.CapabilityRejected(str(exc)))
    except write_loop.ProofStateUnreadable as exc:
        # Same committed-but-unreadable shape as undo: never retryable.
        return error_response(
            ErrorCode.INTERNAL,
            f"the redo committed, but the head's intake is temporarily unreadable ({exc}); "
            "refresh instead of retrying",
            retryable=False, status_code=503)
    except (KeyError, ValueError) as exc:
        return error_response(ErrorCode.BAD_PARAMS, str(exc), retryable=False, status_code=400)
    return with_envelope_fields(deps.tenant_echo(view, tenant_id))


def _checkout_view(co: Any) -> Any:
    """Manifest `checkout` lock → the surface shape `{holder, acquired, expires}`
    or null. GET /versions renders this read-only ("someone else is editing" chip);
    the POST/DELETE .../checkout routes below let the holder TAKE and RELEASE it.

    AN ELAPSED LEASE IS NULL, and the judgment comes from `store.checkout_active`
    rather than from a timestamp compared here. The question this field answers is
    "who is editing RIGHT NOW", and the store's answer for a lapsed lease is
    "nobody": `acquire_checkout_fence` re-grants an expired lock to anyone,
    `release_checkout` lets anyone clear one, and `_lock_authorization` below
    admits a write over one unauthenticated. Neither authority erases the lapsed
    record eagerly (the postgres `load_manifest` rebuilds `checkout` from
    `checkout_holder` whatever `checkout_expires_at` says; the legacy manifest just
    keeps the dict), so returning it verbatim made this read the ONE surface in the
    system that called a lock held while every other path called it free.

    Measured on platform-staging 2026-09-02: a lease that ended 01:56:42Z was still
    published at 15:46Z, so the rail read "Editing locked by sess-72d58f4d…" for 827
    minutes and suppressed write tools that whole time, on a drawing nobody held.

    The client cannot decide this for itself and must not try. The browser clock is
    not an authority on expiry (web/src/checkoutIdentity.js `looksStale`: a clock
    two hours slow wedged the UI, one two hours fast falsely enabled writes), so it
    fails closed on ANY reported holder. Withdrawing the dead record is the server
    saying the one thing only the server can say, and it needs no client change —
    an already-loaded tab stops seeing the phantom on its next refresh.

    A holderless-but-present record (`{}`, which is truthy over the wire) is null
    here for the same reason: `checkout_active` rejects it, so the client no longer
    has to re-reject an empty object one reader at a time.

    `holder` is a DISPLAY LABEL and nothing more. It is public on this read by
    design — the UI's "locked by X" chip needs a name — so it can never be the
    thing that proves ownership; the opaque capability minted at acquire is
    (server/checkout_capability.py).

    The lock GENERATION is deliberately NOT surfaced. It used to be, and that was
    half the replay: a second session read `holder` and `fence` here and presented
    both as its own. It authorizes nothing now, but a client has no use for it
    either (it holds a capability instead), and an ownership generation is not
    something to publish to everyone who can read the drawing.
    """
    import store  # da/store.py; importable via write_loop's sys.path setup

    # `checkout_active` is the store's OWN rule, called rather than copied, so
    # this read and the write paths cannot drift on what "held" means.
    if not store.checkout_active(co):
        return None
    return {"holder": co.get("holder"), "acquired": co.get("acquired"),
            "expires": co.get("expires")}


def _lock_authorization(drawing_id: str, tenant_id: Any, backend: Any,
                        capability: Optional[str]) -> Tuple[Optional[str], Optional[int]]:
    """The ONE ownership gate every mutating drawing route goes through.

    Returns the `(holder, fence)` the store primitives take: the pair read from
    the manifest once the capability proved the caller owns the active lease, or
    `(None, None)` when no lease is active and there is nothing to prove.

    The permitted cases are exactly `da/store.py`'s, so publish, undo and redo
    answer alike and the demo keeps working with no checkout at all:

      * no lock, or an EXPIRED lock -> allowed, unauthenticated by this gate
        (the store re-grants an expired lock to anyone, so treating it as a
        barrier here would wedge a drawing behind a forgotten lease);
      * an ACTIVE lock -> a valid capability for THAT generation, or nothing.

    Raises `checkout_capability.CapabilityRejected` (-> 403) and
    `CapabilityUnavailable` (-> 503); callers render both via `_denied`.
    """
    import store  # da/store.py; importable via write_loop's sys.path setup

    m = store.load_manifest(backend, str(tenant_id), drawing_id)
    co = m.get("checkout")
    if not store.checkout_active(co):
        return None, None
    return checkout_capability.verify(capability, tenant_id, drawing_id, co)


def _denied(exc: Exception) -> JSONResponse:
    """Capability failure -> the §10 envelope. 403 for a caller who cannot prove
    ownership (the answer DELETE .../checkout has always given a non-holder); 503
    for a server that cannot verify anything at all, which is an operator fault
    and must not be reported as an authorization one."""
    if isinstance(exc, checkout_capability.CapabilityUnavailable):
        return error_response(ErrorCode.INTERNAL, str(exc), retryable=True,
                              status_code=503)
    return error_response(ErrorCode.BAD_PARAMS, str(exc), retryable=False,
                          status_code=403)


# The authored-tool provenance a version row may carry. It is the sha256 the
# SERVER measured over the published tool body it holds for the tool id
# (server/tool_loader.py published_tool_source_sha256, stamped in
# server/write_loop.py), the same bytes a genuine `leaf.tool-source.v1`
# receipt hashes; nothing a sandbox returned is ever stored. NOTHING else is
# minted here: a version written by a tool whose body the server does not hold
# carries null, and null means "not established", never "unauthored".
_SOURCE_REF_MAX_LEN = 128          # bound before any regex touches the value
_SOURCE_REF_RE = re.compile(r"\A[0-9a-f]{64}\Z")


def _source_ref(value: Any) -> Optional[str]:
    """Validate a stored `source_ref` on the way OUT. Fails closed to None.

    The manifest is store-owned data, and the PostgreSQL authority's column is
    free text, so a drifted, truncated or hostile value must never reach the
    wire dressed as provenance. Bounded first (a pathological megabyte string
    is rejected on length, never scanned), then charset-validated against the
    exact shape a `leaf.tool-source.v1` receipt digest has: 64 lowercase hex
    characters. Anything else reads as "no provenance", which is the honest
    answer for a value we cannot vouch for. No allocation on the hot path
    beyond the one `str` check; called once per version row."""
    if not isinstance(value, str):
        return None
    if len(value) > _SOURCE_REF_MAX_LEN:
        return None
    return value if _SOURCE_REF_RE.match(value) else None


def _version_row(e: Dict[str, Any]) -> Dict[str, Any]:
    """One manifest `versions[]` entry → the version-history row shape
    (CONTRACT-ADDENDUM §11 manifest fields; missing optional fields → null).

    `source_ref` (added standardization slice 6a) is a NULLABLE addition to a
    frozen shape: every existing key keeps its meaning, and a client that does
    not know the key is unaffected."""
    parent = e.get("parent")
    return {
        "v": int(e["v"]),
        "parent": (int(parent) if parent is not None else None),
        "created": e.get("created"),
        "bytes": e.get("bytes"),
        "sha256": e.get("sha256"),
        "tool": e.get("tool"),
        "workitem_id": e.get("workitem_id"),
        "note": e.get("note"),
        "source_ref": _source_ref(e.get("source_ref")),
        **({"plan_sha256": e["plan_sha256"], "parent_version": e["parent_version"]}
           if "plan_sha256" in e else {}),
    }


def _entity_identity(kind: str, entity: Dict[str, Any]) -> Any:
    """A stable-enough key for one intake entity across two version payloads.

    Every entity in the cached demo schema (polylines/inserts/faces3d) carries
    a `handle`, and that is the real identity — the same handle survives a
    panel-transform/v1 move or an added-layer edit. An entity with no handle
    (schema drift, or a future entity kind) falls back to a content hash, which
    still recognizes an UNCHANGED entity across versions but cannot tell a
    modified handle-less entity from a delete+add — there is no id to hang
    "modified" on, so it reads as one of each. That is the honest limit of a
    read-time diff over opaque JSON, not a bug.

    Two more documented limits of the identity model: DUPLICATE handles within
    one kind collapse to one map entry (last wins), so a parent with two "A"
    polylines and a child with one reads as unchanged rather than one delete —
    the store never mints duplicate handles, so this only occurs on corrupt
    payloads; and an entity MOVING between kinds (same handle, polylines →
    inserts) counts as one add plus one delete, because kind is part of the
    identity key."""
    handle = entity.get("handle") if isinstance(entity, dict) else None
    if isinstance(handle, str) and handle:
        return (kind, "handle", handle)
    canon = json.dumps(entity, sort_keys=True, default=str)
    return (kind, "hash", hashlib.sha256(canon.encode("utf-8")).hexdigest())


_HISTORY_DELTA_KINDS = ("polylines", "inserts", "faces3d")
_HISTORY_LAYOUT_KINDS = (
    *_HISTORY_DELTA_KINDS, "texts", "circles", "arcs", "dimensions", "splines", "mleaders",
)


def _entity_map(intake: Dict[str, Any]) -> Dict[Any, Dict[str, Any]]:
    out: Dict[Any, Dict[str, Any]] = {}
    for kind in _HISTORY_DELTA_KINDS:
        for entity in (intake.get(kind) or []):
            if isinstance(entity, dict):
                out[_entity_identity(kind, entity)] = entity
    return out


def _entity_location(entity: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    if entity.get("space") != "paper":
        return "model", None
    layout = entity.get("layout")
    return "paper", layout if isinstance(layout, str) and layout else None


def _layout_entities(intake: Dict[str, Any]) -> Iterator[Tuple[str, Dict[str, Any]]]:
    ownership = {}
    records = intake.get("paper_entity_locations")
    if isinstance(records, list):
        for record in records:
            if not isinstance(record, dict):
                continue
            kind, handle, layout = (record.get(key) for key in ("kind", "handle", "layout"))
            if (kind in _HISTORY_LAYOUT_KINDS and isinstance(handle, str) and handle
                    and isinstance(layout, str) and layout):
                ownership[kind, handle.casefold()] = {**record, "space": "paper"}
    for kind in _HISTORY_LAYOUT_KINDS:
        entities = intake.get(kind)
        if isinstance(entities, list):
            for entity in entities:
                if isinstance(entity, dict):
                    handle = entity.get("handle")
                    if isinstance(handle, str) and (kind, handle.casefold()) in ownership:
                        continue
                    yield kind, entity
    for (kind, _), entity in ownership.items():
        yield kind, entity


def _paper_layouts(intake: Dict[str, Any]) -> List[Optional[str]]:
    names = {
        _entity_location(entity)[1]
        for _, entity in _layout_entities(intake)
        if entity.get("space") == "paper"
    }
    return sorted(names, key=lambda name: (name is None, name or ""))


def _entity_locations(intake: Dict[str, Any]) -> Dict[Tuple[str, str], Tuple[str, Optional[str]]]:
    locations = {}
    for kind, entity in _layout_entities(intake):
        handle = entity.get("handle")
        if isinstance(handle, str) and handle:
            locations[kind, handle] = _entity_location(entity)
    return locations


def _layout_changes(parent: Dict[str, Any], child: Dict[str, Any]) -> List[Dict[str, Any]]:
    prior_locations = _entity_locations(parent)
    changes = []
    for (kind, handle), (to_space, to_layout) in _entity_locations(child).items():
        prior = prior_locations.get((kind, handle))
        if prior is not None and prior != (to_space, to_layout):
            from_space, from_layout = prior
            if (from_space == to_space == "paper"
                    and bool(parent.get("paper_entity_locations")) != bool(child.get("paper_entity_locations"))
                    and (from_layout is None or to_layout is None)):
                # Resolving a previously unnamed sheet does not establish a move.
                continue
            changes.append({
                "kind": kind, "handle": handle,
                "from_space": from_space, "from_layout": from_layout,
                "to_space": to_space, "to_layout": to_layout,
            })
    return changes


def _version_comparison(parent_intake: Dict[str, Any], child_intake: Dict[str, Any],
                        include_layer_changes: bool, include_layout_changes: bool) -> Dict[str, Any]:
    """Compare stored intake entities by stable identity."""
    from dxf_intake import polyline_for_snapshot

    parent_map = _entity_map(parent_intake or {})
    child_map = _entity_map(child_intake or {})
    # A handle-less polyline's full hash changes when type metadata first
    # appears. Match its legacy hash only if there is no exact match.
    for current, other in ((child_map, parent_map), (parent_map, child_map)):
        unmatched = [key for key in current if key[:2] == ("polylines", "hash") and key not in other]
        for key in unmatched:
            entity = current[key]
            if "dxfType" in entity:
                legacy = _entity_identity("polylines", polyline_for_snapshot(entity, {}))
                if legacy in other and legacy not in current:
                    current[legacy] = current.pop(key)
    added = modified = deleted = 0
    layer_changes = []
    for ident, entity in child_map.items():
        prior = parent_map.get(ident)
        if prior is None:
            added += 1
        elif prior != entity:
            if ident[0] == "polylines" and polyline_for_snapshot(entity, prior) == polyline_for_snapshot(prior, entity):
                continue
            modified += 1
            if include_layer_changes and ident[1] == "handle":
                from_layer = prior.get("layer")
                to_layer = entity.get("layer")
                if (isinstance(from_layer, str) and isinstance(to_layer, str)
                        and from_layer != to_layer):
                    layer_changes.append({
                        "kind": ident[0], "handle": ident[2],
                        "from_layer": from_layer, "to_layer": to_layer,
                    })
    for ident in parent_map:
        if ident not in child_map:
            deleted += 1
    comparison: Dict[str, Any] = {
        "delta": {"added": added, "modified": modified, "deleted": deleted},
    }
    if include_layer_changes:
        comparison["layer_changes"] = layer_changes
    if include_layout_changes:
        comparison["layout_changes"] = _layout_changes(parent_intake, child_intake)
    return comparison


def _version_comparisons(
    backend: Any, tenant_id: str, drawing_id: str,
    entries: List[Dict[str, Any]], include_layer_changes: bool, include_layout_changes: bool,
) -> Tuple[Dict[int, Dict[str, Any]], Dict[int, str], Dict[int, List[Optional[str]]]]:
    """Return available comparisons, observed mismatches and paper-space inventory."""
    cache: Dict[int, Optional[Dict[str, Any]]] = {}
    expected = {int(e["v"]): e.get("sha256") for e in entries}
    mismatches: Dict[int, str] = {}

    def _load(v: int) -> Optional[Dict[str, Any]]:
        if v not in cache:
            try:
                _, intake = write_loop.read_intake(
                    backend, tenant_id, drawing_id, v, expected_source_sha256=expected.get(v),
                )
                intake = intake if isinstance(intake, dict) else None
            except write_loop.IntakeSourceDigestMismatch as exc:
                mismatches[v] = exc.observed_sha256
                intake = None
            except (KeyError, ValueError, TypeError,
                    write_loop.ProofStateUnreadable):
                # Unreadable proof state degrades this ROW's delta to null;
                # a transient blip must not 500 the whole chain listing.
                intake = None
            cache[v] = intake
        return cache[v]

    out: Dict[int, Dict[str, Any]] = {}
    layouts: Dict[int, List[Optional[str]]] = {}
    for e in entries:
        v = int(e["v"])
        parent = e.get("parent")
        child_intake = _load(v)
        if include_layout_changes and child_intake is not None:
            layouts[v] = _paper_layouts(child_intake)
        if parent is None:
            continue
        parent_intake = _load(int(parent))
        if parent_intake is None or child_intake is None:
            continue
        try:
            out[v] = _version_comparison(
                parent_intake, child_intake, include_layer_changes, include_layout_changes,
            )
        except (KeyError, ValueError, TypeError):
            # Expected malformed-data failures only: a programming defect must
            # surface as a 500, not vanish into a delta:null row.
            continue
    return out, mismatches, layouts


@router.get("/api/drawings/{drawing_id}/versions")
def get_versions(drawing_id: str, include_deltas: bool = False,
                 include_layer_changes: bool = False,
                 tenant_id: str = Depends(deps.require_active_tenant),
                 include_layout_changes: bool = False) -> Dict[str, Any]:
    """Full version-history chain straight from the store manifest — the read the
    UI's version-chain popover needs (undo/redo only stepped head one hop).

    §10-enveloped `{drawing_id, head, latest, versions:[{v, parent, created, bytes,
    sha256, tool, workitem_id, note, delta}], checkout: {holder, acquired,
    expires}|null}` (§14: `checkout` is the single-writer lock from the
    manifest, read-only — no acquire/release this wave). `delta` is
    `{added, modified, deleted}` computed HERE, at read time, by diffing this
    version's stored payload against its parent's (see `_version_comparisons`); it
    is `null` for the root or an unavailable, unreadable or mismatched source
    on either side. With `include_deltas=1`, a mismatch also adds
    `observed_sha256` beside the recorded `sha256` on the affected row.
    `include_layer_changes=1` requests the delta plus `layer_changes`, a list of
    stable entity handles, kinds and exact before/after layer names for this
    parent comparison. An available comparison with no moves has an empty
    list. The root and unavailable comparisons have `layer_changes: null`.
    `include_layout_changes=1` also requests each revision's `paper_layouts`,
    the exact names of paper spaces represented in its saved intake and skipped
    by model-space tools. A null list item denotes unnamed paper space. An
    unreadable intake has a null inventory. `layout_changes` describes moves
    for the delta's stable handles, with null layout names in model space.
    Same 404 pattern as the intake route for
    an unknown drawing (the well-known `demo` bootstraps on first read at
    APS_LIVE=0; any other unknown drawing → BAD_PARAMS 404)."""
    import store  # da/store.py; importable via write_loop's sys.path setup (imported above)

    backend = _backend(str(tenant_id))
    try:
        write_loop.ensure_demo_drawing(backend, str(tenant_id), drawing_id)
    except (KeyError, ValueError) as exc:
        return error_response(ErrorCode.BAD_PARAMS, f"drawing unavailable: {exc}",
                              retryable=False, status_code=404)
    try:
        m = store.load_manifest(backend, str(tenant_id), drawing_id)
    except KeyError as exc:
        # Missing is a caller-visible 404. A malformed manifest raises a
        # ValueError subclass and must remain a server fault instead of being
        # mislabeled as an unavailable drawing.
        return error_response(ErrorCode.BAD_PARAMS, f"drawing unavailable: {exc}",
                              retryable=False, status_code=404)
    entries = m.get("versions", [])
    # Deltas are OPT-IN (?include_deltas=1): computing them loads and parses
    # EVERY version payload (O(N) blob reads, O(N^2) row work under the
    # PostgreSQL authority), and the app hits this route at startup merely to
    # read checkout state. Only the version list asks for deltas (the ONE
    # `VersionList` primitive behind /app's history drawer and /try's Versions
    # tab, slice 6a), and the default response shape stays exactly what it
    # was before this feature.
    rows = []
    if include_deltas or include_layer_changes or include_layout_changes:
        comparisons, mismatches, layouts = _version_comparisons(
            backend, str(tenant_id), drawing_id, entries,
            include_layer_changes, include_layout_changes,
        )
        unavailable: Dict[str, Any] = {"delta": None}
        if include_layer_changes:
            unavailable["layer_changes"] = None
        if include_layout_changes:
            unavailable["layout_changes"] = None
        for e in entries:
            row = _version_row(e)
            row.update(comparisons.get(row["v"], unavailable))
            if include_layout_changes:
                row["paper_layouts"] = layouts.get(row["v"])
            if row["v"] in mismatches:
                row["observed_sha256"] = mismatches[row["v"]]
            rows.append(row)
    else:
        rows = [_version_row(e) for e in entries]
    view = {
        "drawing_id": drawing_id,
        "head": int(m["head"]),
        "latest": int(m["latest"]),
        "versions": rows,
        "checkout": _checkout_view(m.get("checkout")),  # single-writer lock (read-only)
    }
    return with_envelope_fields(deps.tenant_echo(view, tenant_id))


MAX_CAD_SYNC_STATE_BYTES = 4 * 1024


class _CadSyncState(BaseModel):
    pull_requested_version: StrictInt | None = Field(default=None, ge=1)
    pull_requested_at: AwareDatetime | None = None
    last_pulled_version: StrictInt | None = Field(default=None, ge=1)
    last_pulled_at: AwareDatetime | None = None
    last_published_version: StrictInt | None = Field(default=None, ge=1)
    last_published_at: AwareDatetime | None = None


class DrawingSyncAck(BaseModel):
    cursor_version: StrictInt
    direction: Literal["pull", "publish"]


def _read_sync_state(backend, tenant_id: str, drawing_id: str) -> dict:
    import store

    try:
        raw = backend.get(store.cad_sync_state_key(tenant_id, drawing_id))
    except KeyError:
        return {}
    if len(raw) > MAX_CAD_SYNC_STATE_BYTES:
        raise ValueError("drawing sync state exceeds its size limit")
    try:
        return _CadSyncState.model_validate_json(raw).model_dump(exclude_none=True)
    except ValidationError:
        raise ValueError("malformed drawing sync state") from None


def _write_sync_state(backend, tenant_id: str, drawing_id: str, state: dict) -> None:
    import store

    raw = json.dumps(state, default=datetime.isoformat, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_CAD_SYNC_STATE_BYTES:
        raise ValueError("drawing sync state exceeds its size limit")
    backend.put(store.cad_sync_state_key(tenant_id, drawing_id), raw)


def _drawing_sync_status(drawing_id: str, manifest: dict, sync: dict) -> dict:
    head = int(manifest["head"])
    entry = next((row for row in manifest["versions"] if int(row["v"]) == head), None)
    if entry is None:
        raise ValueError("drawing manifest has no entry for its head")
    source = entry.get("source") or entry.get("tool")
    if isinstance(source, str):
        source = _HOST_PUBLISH_SOURCES.get(source, source)
    requested = sync.get("pull_requested_version")
    pulled = sync.get("last_pulled_version")
    published = sync.get("last_published_version")
    pulled_at = sync.get("last_pulled_at")
    published_at = sync.get("last_published_at")
    pending = requested is not None and (pulled or 0) < requested <= head
    synced_at = max((stamp for stamp in (pulled_at, published_at) if stamp is not None), default=None)
    state = "idle"
    # Undo can move head behind a cursor already acknowledged by AutoCAD.
    # That cursor cannot pull backwards; redo or reopen the current head first.
    if max(pulled or 0, published or 0) > head:
        state = "diverged"
    elif pending:
        state = "waiting_for_cad_pull"
    elif synced_at is not None and max(pulled or 0, published or 0) == head:
        state = "synced"
    return {
        "drawing_id": drawing_id,
        "head": head,
        "head_created_at": entry.get("created"),
        "head_source": source,
        "head_has_plan": "plan_sha256" in entry,
        "pull_requested_version": requested,
        "pull_requested_at": sync.get("pull_requested_at"),
        "last_pulled_version": pulled,
        "last_pulled_at": pulled_at,
        "last_published_version": published,
        "last_published_at": published_at,
        "pending_pull": pending,
        "synced_at": synced_at,
        "state": state,
        "detail": ("AutoCAD is ahead of the drawing head. Redo the drawing or reopen the current head in AutoCAD before syncing."
                   if state == "diverged" else None),
    }


def _record_drawing_sync(sync: dict, version: int, direction: str) -> bool:
    """Keep cursor receipts monotonic across duplicate or out-of-order acks."""
    cursor = "last_pulled" if direction == "pull" else "last_published"
    changed = False
    if version > sync.get(f"{cursor}_version", 0):
        sync[f"{cursor}_version"] = version
        sync[f"{cursor}_at"] = datetime.now(timezone.utc)
        changed = True
    requested = sync.get("pull_requested_version")
    if direction == "pull" and requested is not None and version >= requested:
        sync.pop("pull_requested_version")
        sync.pop("pull_requested_at", None)
        changed = True
    return changed


def _sync_drawing_id(drawing_id: str) -> str:
    match = re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", drawing_id)
    if not match:
        raise HTTPException(status_code=400, detail="malformed drawing id")
    return match.group(0)


@router.get("/api/drawings/{drawing_id}/sync-status")
def get_drawing_sync_status(response: Response, drawing_id: str = Depends(_sync_drawing_id),
                            tenant_id: str = Depends(deps.require_active_tenant)):
    import store

    backend = _backend(str(tenant_id))
    try:
        manifest = store.load_manifest(backend, str(tenant_id), drawing_id)
    except KeyError:
        return error_response(ErrorCode.BAD_PARAMS, "drawing unavailable", False, status_code=404)
    response.headers["Cache-Control"] = "private, no-store"
    sync = _read_sync_state(backend, str(tenant_id), drawing_id)
    return _drawing_sync_status(drawing_id, manifest, sync)


@router.post("/api/drawings/{drawing_id}/sync-request")
def request_drawing_sync(drawing_id: str = Depends(_sync_drawing_id),
                         tenant_id: str = Depends(deps.require_active_tenant)):
    import store

    tid = str(tenant_id)
    backend = _backend(tid)
    try:
        with store.cad_sync_state_guard(backend, tid, drawing_id) as manifest:
            sync = _read_sync_state(backend, tid, drawing_id)
            status = _drawing_sync_status(drawing_id, manifest, sync)
            head = status["head"]
            if status["state"] == "diverged":
                error = error_obj(ErrorCode.BAD_PARAMS, status["detail"], False)
                error["error_code"] = "cad_cursor_ahead"
                return JSONResponse(status_code=409, content=with_envelope_fields({"error": error}))
            if status["state"] == "synced":
                return status
            if not status["head_has_plan"]:
                error = error_obj(ErrorCode.BAD_PARAMS, "this version has no stored mutation plan", False)
                error["error_code"] = "no_plan"
                return JSONResponse(status_code=409, content=with_envelope_fields({"error": error}))
            if status["pull_requested_version"] != head:
                sync["pull_requested_version"] = head
                sync["pull_requested_at"] = datetime.now(timezone.utc)
                _write_sync_state(backend, tid, drawing_id, sync)
            return _drawing_sync_status(drawing_id, manifest, sync)
    except KeyError:
        return error_response(ErrorCode.BAD_PARAMS, "drawing unavailable", False, status_code=404)


@router.post("/api/drawings/{drawing_id}/sync-ack")
def ack_drawing_sync(ack: DrawingSyncAck, drawing_id: str = Depends(_sync_drawing_id),
                     tenant_id: str = Depends(deps.require_active_tenant)):
    import store

    tid = str(tenant_id)
    backend = _backend(tid)
    try:
        with store.cad_sync_state_guard(backend, tid, drawing_id) as manifest:
            if not 1 <= ack.cursor_version <= int(manifest["head"]):
                return error_response(ErrorCode.BAD_PARAMS, "cursor version must be between 1 and head",
                                      False, status_code=400)
            sync = _read_sync_state(backend, tid, drawing_id)
            if _record_drawing_sync(sync, ack.cursor_version, ack.direction):
                _write_sync_state(backend, tid, drawing_id, sync)
            return _drawing_sync_status(drawing_id, manifest, sync)
    except KeyError:
        return error_response(ErrorCode.BAD_PARAMS, "drawing unavailable", False, status_code=404)


def restore_drawing_version(tenant_id: str, drawing_id: str, target_version: int,
                            *, actor: str, holder: Optional[str] = None,
                            fence: Optional[int] = None,
                            backend: Any = None) -> RestoredDrawingVersion:
    """Copy one readable immutable version forward through the safe write path.

    Both drawing-version and checkpoint restores use this service so every
    restore validates intake, holds the cutover guard, uses the store's
    parent-head compare-and-set, enforces the checkout fence, and publishes the
    new version's intake cache and any bound edited DXF.
    """
    import store

    backend = backend if backend is not None else _backend(tenant_id)
    try:
        source_v, source_key, source_entry = store.resolve_version_entry(
            backend, tenant_id, drawing_id, int(target_version))
        source_bytes = backend.get(source_key)
    except (KeyError, ValueError) as exc:
        raise RestoreSourceUnavailable(str(exc)) from exc

    # The source version's provenance comes out of the SAME manifest read that
    # just proved the version exists (`resolve_version_entry` threads the row
    # out), validated on the way through like every other reader of the
    # column. A row without one restores as null: the restoring actor is not
    # an author.
    source_ref: Optional[str] = _source_ref(source_entry.get("source_ref"))
    source_bundle = None
    if (source_entry.get("note") or "").startswith("solar-bundle:"):
        try:
            source_bundle = store.read_graph_bundle(backend, tenant_id, drawing_id, source_v)
        except (KeyError, ValueError) as exc:
            raise RestoreSourceUnreadable(str(exc)) from exc

    try:
        _, source_intake = write_loop.read_intake(
            backend, tenant_id, drawing_id, source_v)
        if not isinstance(source_intake, dict):
            raise ValueError("intake payload is not an object")
    except write_loop.ProofStateUnreadable:
        raise
    except (KeyError, ValueError) as exc:
        raise RestoreSourceUnreadable(str(exc)) from exc

    source_payload = write_loop._json_object_or_none(source_bytes)
    edited_source = None
    if source_payload is not None:
        try:
            edited_source = write_loop.read_bound_edited_source(
                backend, tenant_id, drawing_id, source_v, source_bytes, source_payload)
        except (KeyError, OSError, ValueError) as exc:
            raise RestoreSourceUnreadable(str(exc)) from exc

    restored_edited_source = None
    with _RESTORE_LOCK:
        try:
            with write_loop.drawing_mutation_refusal_guard() as refusal:
                if refusal is not None:
                    raise RestoreMutationsDisabled(refusal)
                try:
                    manifest = store.load_manifest(backend, tenant_id, drawing_id)
                except (KeyError, ValueError) as exc:
                    raise RestoreDrawingUnavailable(str(exc)) from exc
                parent_version = int(manifest["head"])
                put_holder = holder if holder is not None else store.ANONYMOUS_HOLDER
                graph_bundle = None
                if source_bundle is not None:
                    _, _, parent_entry = store.resolve_version_entry(
                        backend, tenant_id, drawing_id, parent_version)
                    parent_rev = None
                    if (parent_entry.get("note") or "").startswith("solar-bundle:"):
                        parent_rev = store.read_graph_bundle(
                            backend, tenant_id, drawing_id, parent_version,
                            project_id=source_bundle["receipt"]["project_id"])["graph"]["rev"]
                    graph_bundle = {name: source_bundle[name]
                                    for name in ("graph", "intake", "mapping")}
                    graph_bundle.update(
                        project_id=source_bundle["receipt"]["project_id"],
                        apply_id=f"restore-{source_v}-from-{parent_version}",
                        source_version=parent_version, source_sha256=parent_entry["sha256"],
                        source_rev=parent_rev, restore_version=source_v)
                    if "physical" in source_bundle:
                        graph_bundle["physical"] = source_bundle["physical"]
                try:
                    new_version = write_loop._put_bytes_version(
                        backend, tenant_id, drawing_id, source_bytes,
                        parent_version=parent_version,
                        meta={"tool": actor,
                              "note": f"{actor} of version {target_version}",
                              "source_ref": source_ref},
                        holder=put_holder, fence=fence,
                        require_parent_is_head=True,
                        graph_bundle=graph_bundle,
                    )
                except ValueError as exc:
                    raise RestoreCommitRejected(str(exc)) from exc
                if edited_source is not None:
                    try:
                        write_loop.publish_edited_source(
                            backend, tenant_id, drawing_id, new_version, edited_source, source_bytes)
                        restored_edited_source = edited_source == write_loop.read_bound_edited_source(
                            backend, tenant_id, drawing_id, new_version, source_bytes, source_payload)
                    except Exception:  # noqa: BLE001 - the immutable head committed
                        restored_edited_source = False
                restored_head_readable = True
                try:
                    if source_bundle is None:
                        write_loop.publish_intake_cache(
                            backend, tenant_id, drawing_id, new_version,
                            source_bytes, source_intake)
                except Exception:  # noqa: BLE001 - the immutable head committed
                    restored_head_readable = source_payload is not None
        except store.CheckoutDenied as exc:
            raise RestoreCheckoutDenied(str(exc)) from exc

    return RestoredDrawingVersion(
        version=int(new_version),
        parent_version=parent_version,
        restored_head_readable=restored_head_readable,
        source_ref=source_ref,
        restored_edited_source=restored_edited_source,
    )


@router.post("/api/drawings/{drawing_id}/versions/{version}/restore")
def restore_version(drawing_id: str, version: int,
                    tenant_id: str = Depends(deps.require_active_tenant),
                    x_checkout_capability: Optional[str] = Header(default=None)) -> Any:
    """Restore-as-new-head: append a NEW version whose stored payload equals
    `version`'s, with `parent` = the CURRENT head. History is never rewritten —
    restoring is an ordinary write (new v, chain intact), not a rollback of the
    manifest. Composes existing primitives only (`write_loop.read_intake`,
    `write_loop._put_bytes_version` → `store.put_drawing`); neither is modified
    here.

    Same single-writer gate as undo/redo/publish (`_lock_authorization`): an
    ACTIVE checkout needs a valid `X-Checkout-Capability` for the current
    lease, else 403; a server that cannot verify at all answers 503. A
    malformed/unresolvable DRAWING id answers 400, matching undo/redo (see the
    note on those routes). Restoring a version absent from THIS drawing's
    chain answers 404 — the same shape GET .../intake already gives for an
    unknown version, since the drawing itself is fine and only the version
    argument is bad."""
    blocked = _mutation_gate("drawings.restore_version")
    if blocked is not None:
        return blocked
    import store  # da/store.py; importable via write_loop's sys.path setup

    backend = _backend(str(tenant_id))
    try:
        write_loop.ensure_demo_drawing(backend, str(tenant_id), drawing_id)
        holder, fence = _lock_authorization(drawing_id, tenant_id, backend,
                                            x_checkout_capability)
    except (checkout_capability.CapabilityRejected,
            checkout_capability.CapabilityUnavailable) as exc:
        return _denied(exc)
    except (KeyError, ValueError) as exc:
        return error_response(ErrorCode.BAD_PARAMS, str(exc), retryable=False,
                              status_code=400)

    try:
        restored = restore_drawing_version(
            str(tenant_id), drawing_id, int(version), actor="restore",
            holder=holder, fence=fence, backend=backend)
    except RestoreSourceUnavailable as exc:
        return error_response(ErrorCode.BAD_PARAMS,
                              f"version {version} unavailable: {exc}",
                              retryable=False, status_code=404)
    except write_loop.ProofStateUnreadable as exc:
        return error_response(ErrorCode.INTERNAL, str(exc), retryable=True,
                              status_code=503)
    except RestoreSourceUnreadable as exc:
        return error_response(
            ErrorCode.BAD_PARAMS,
            f"version {version} is not readable as intake ({exc}); "
            "restoring it would produce an unusable head",
            retryable=False, status_code=422)
    except RestoreMutationsDisabled as exc:
        return _mutation_refused(
            exc.reason, surface="drawings.restore_version.commit")
    except RestoreDrawingUnavailable as exc:
        if isinstance(exc.__cause__, KeyError):
            return error_response(ErrorCode.BAD_PARAMS, f"drawing unavailable: {exc}",
                                  retryable=False, status_code=404)
        return error_response(ErrorCode.BAD_PARAMS, str(exc), retryable=False,
                              status_code=400)
    except RestoreCommitRejected as exc:
        return error_response(ErrorCode.BAD_PARAMS, f"restore could not commit: {exc}",
                              retryable=True, status_code=409)
    except RestoreCheckoutDenied as exc:
        return _denied(checkout_capability.CapabilityRejected(str(exc)))

    view = deps.tenant_echo({
        "drawing_id": drawing_id,
        "restored_from": int(version),
        "new_version": {"drawing_id": drawing_id, "version": restored.version,
                        "parent": restored.parent_version,
                        # Slice 6a: the row the client is about to render
                        # already knows its provenance, so the drawer need not
                        # re-read the chain to draw the chip.
                        "source_ref": restored.source_ref},
        "head": restored.version,
        "latest": restored.version,
        # False only in the narrow committed-but-mirror-failed live case: the
        # head exists and is immutable, but its intake cache could not be
        # written, so viewers cannot read it until the cache is repaired.
        "restored_head_readable": restored.restored_head_readable,
    }, tenant_id)
    if restored.restored_edited_source is not None:
        view["restored_edited_source"] = restored.restored_edited_source
    return with_envelope_fields(view)


# sf-w2-combiner-intake-survives-saves: the stored intake keys a browser CAD edit cannot describe. A DXF
# save replaces the version payload with the parse of the edited bytes, which never holds these keys, so the
# save copies them from the version it replaces: the embedded solar design graph and its digest, and the
# combiner intake and panel-group outlines the solar-combiners tool reads. Graph commits, the mock writer,
# restore and the combiner intake import already keep them.
SOLAR_CARRIED_KEYS = ("solar_design_graph", "solar_design_graph_sha256", "combiner_intake", "panel_groups")


def _carry_solar_state(backend, tenant_id: str, drawing_id: str, parent_version: int,
                       intake: Dict[str, Any], parent_bytes: Optional[bytes] = None):
    """(payload intake, None) or (None, refusal) for a DXF save over `parent_version`.

    Each SOLAR_CARRIED_KEYS key the parent's stored intake holds is copied onto the parsed edit, its value
    unchanged. A generic edited.dxf upload also inherits the parent's drawing name when available.
    A parent version the manifest does not name carries nothing: it cannot be the head,
    so the store's compare-and-set refuses the save as before. Every named parent's bytes are checked
    against its manifest digest before parsing, whether or not it carries solar keys. Parent bytes that
    match the digest but are not a JSON object (a DWG source) carry nothing. Fails closed: a named parent
    whose bytes cannot be read answers 503 and one whose bytes do not match its manifest digest answers
    500, so a read fault never drops a solar design;
    a carried intake past the design bound (solar_design_graph._bounded_json, which every later graph
    commit applies) answers 413. Nothing is written on any refusal. Cost: one manifest read, at most one
    blob read (none when the caller passes the bytes it already holds), one digest per save, one JSON
    parse of the parent and, only when something is carried, one bound pass."""
    import store  # da/store.py; importable via write_loop's sys.path setup

    try:
        _, key, entry = store.resolve_version_entry(backend, tenant_id, drawing_id, int(parent_version))
    except (KeyError, ValueError):
        return intake, None
    try:
        raw = parent_bytes if parent_bytes is not None else backend.get(key)
    except (KeyError, OSError):
        return None, error_response(
            ErrorCode.INTERNAL,
            "the version this save replaces could not be read, so its solar design could not be "
            "carried; nothing was saved", retryable=True, status_code=503)
    if hashlib.sha256(raw).hexdigest() != entry.get("sha256"):
        return None, error_response(
            ErrorCode.INTERNAL,
            "the version this save replaces does not match its stored record; nothing was saved",
            retryable=False, status_code=500)
    try:
        parent = json.loads(raw)
    except (ValueError, RecursionError):
        return intake, None
    if type(parent) is not dict:
        return intake, None
    parent_name = parent.get("dwg")
    if intake["dwg"].lower() == "edited.dxf" and isinstance(parent_name, str) and parent_name:
        intake["dwg"] = parent_name
    carried = {name: parent[name] for name in SOLAR_CARRIED_KEYS if name in parent}
    if not carried:
        return intake, None
    merged = dict(intake, **carried)
    try:
        solar_design_graph._bounded_json(merged)
    except solar_design_graph.GraphValidationError:
        return None, error_response(
            ErrorCode.BAD_PARAMS,
            "the edited drawing and its solar design together exceed the stored design bound; "
            "nothing was saved", retryable=False, status_code=413)
    return merged, None


def _complete_edited_dxf(data: bytes) -> bool:
    """Check record framing before a parsed upload can become a revision."""
    section = None
    awaiting_section_name = False
    inside_block = False
    seen_section = False
    with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8-sig", errors="replace") as lines:
        for code_line in lines:
            value_line = next(lines, None)
            if value_line is None:
                return False
            try:
                code = int(code_line)
            except ValueError:
                return False
            value = value_line.strip()
            if code == 999:
                continue
            if awaiting_section_name:
                if code != 2 or not value:
                    return False
                section = value.upper()
                awaiting_section_name = False
                seen_section = True
            elif (code, value) == (0, "SECTION"):
                if section is not None:
                    return False
                awaiting_section_name = True
            elif (code, value) == (0, "EOF"):
                return seen_section and section is None and all(not line.strip() for line in lines)
            elif section is None:
                return False
            elif (code, value) == (0, "ENDSEC"):
                if inside_block:
                    return False
                section = None
            elif section == "BLOCKS" and code == 0:
                if value == "BLOCK":
                    if inside_block:
                        return False
                    inside_block = True
                elif value == "ENDBLK":
                    if not inside_block:
                        return False
                    inside_block = False
    return False


def _receive_edited_dxf(file: UploadFile, source_digest: str):
    """The integrity half every browser-edit save shares (F-3 and the W4g-3
    plan route): read the body under the upload cap, refuse a non-.dxf name,
    recompute the sha256 and refuse a digest mismatch, parse through the real
    intake path. Returns (bytes, digest, intake) or the typed refusal."""
    import dxf_intake

    cap = guest_uploads.max_upload_bytes()
    try:
        data = file.file.read(cap + 1)
    except Exception:  # noqa: BLE001 — transport read faults answer typed, never a plain 500
        return error_response(ErrorCode.BAD_PARAMS,
                              "could not read the uploaded body",
                              retryable=True, status_code=400)
    if len(data) > cap:
        return error_response(ErrorCode.BAD_PARAMS,
                              f"file exceeds the {cap} byte cap",
                              retryable=False, status_code=413)
    if not str(file.filename or "").lower().endswith(".dxf"):
        return error_response(ErrorCode.BAD_PARAMS,
                              "edited saves accept .dxf only",
                              retryable=False, status_code=400)
    actual_digest = hashlib.sha256(data).hexdigest()
    if not text_matches(actual_digest, str(source_digest or "").lower()):
        return error_response(
            ErrorCode.BAD_PARAMS,
            "source_digest does not match the received bytes; refusing to "
            "version a payload that differs from what was edited",
            retryable=False, status_code=400)
    try:
        intake = dxf_intake.parse_dxf_bytes(
            data, source_name=file.filename or "edited.dxf", include_model_entity_counts=True,
            include_paper_entity_locations=True,
        )
        # Intake recovers partial drawings for viewing. A save must not make
        # recovered geometry the active revision when the upload is incomplete.
        if not _complete_edited_dxf(data):
            raise dxf_intake.DxfParseError("incomplete or invalid DXF framing")
    except dxf_intake.DxfParseError as exc:
        return error_response(ErrorCode.BAD_PARAMS,
                              f"edited document does not parse: {exc}",
                              retryable=False, status_code=422)
    # This DXF producer reads all width groups. Persist that fact for the next
    # save's base, independently of which mutation leg this request will use.
    intake["polylineWidthCovered"] = True
    return data, actual_digest, intake


@router.post("/api/drawings/{drawing_id}/versions/edited")
def save_edited_version(drawing_id: str,
                        file: UploadFile = File(...),
                        parent_version: int = Form(...),
                        source_digest: str = Form(...),
                        tenant_id: str = Depends(deps.require_active_tenant),
                        x_checkout_capability: Optional[str] = Header(default=None),
                        origin: Optional[str] = Form(default=None)) -> Any:
    """Card F-3 (persistence leg): save a browser-edited DXF as a NEW VERSION
    of this drawing — the editing surface's write-back into the same
    versioned-control chain every other write uses.

    Contract, hardened end to end:
      - the client sends the sha256 it computed over the exact bytes it
        edited; the server recomputes and refuses a mismatch (400) — a
        corrupted or tampered body can never become a version;
      - the bytes must PARSE through the real intake path (422 otherwise):
        the stored version payload IS that intake JSON (the chain's idiom,
        viewer-readable with no cache machinery), while the raw full-fidelity
        DXF is stored digest-bound at the version's `.edited.dxf` sidecar;
      - parent_version is compare-and-set against the CURRENT head
        (require_parent_is_head): a save over a moved head answers 409 and
        writes nothing — refresh, re-open, re-edit;
      - same single-writer gate as undo/redo/restore (_lock_authorization),
        same drain fence (_mutation_gate + the store commit guard inside
        _put_bytes_version), same 403/503 taxonomy;
      - the receipt names both digests and a truthful cost: the edit ran in
        the tenant's own browser, so engine cost is exactly 0.
    """
    blocked = _mutation_gate("drawings.save_edited_version")
    if blocked is not None:
        return blocked
    import store  # da/store.py; importable via write_loop's sys.path setup
    import dxf_intake

    # Taint barrier at the boundary: the drawing id is a URL path parameter
    # and flows into store keys, so it is validated HERE before any store
    # call. The regex is a LITERAL, deliberately: static analysis can prove
    # a literal admits no separator or traversal characters, while the same
    # pattern behind a variable earns no barrier credit (measured on this
    # PR's CodeQL run). test_save_edited_version.py pins this literal equal
    # to the ONE shared canonical-id rule so the two can never drift.
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", drawing_id or ""):
        return error_response(ErrorCode.BAD_PARAMS,
                              "malformed drawing id",
                              retryable=False, status_code=400)
    drawing_id = str(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", drawing_id).group(0))

    received = _receive_edited_dxf(file, source_digest)
    if isinstance(received, JSONResponse):
        return received
    data, actual_digest, intake = received

    backend = _backend(str(tenant_id))
    try:
        write_loop.ensure_demo_drawing(backend, str(tenant_id), drawing_id)
        holder, fence = _lock_authorization(drawing_id, tenant_id, backend,
                                            x_checkout_capability)
    except (checkout_capability.CapabilityRejected,
            checkout_capability.CapabilityUnavailable) as exc:
        return _denied(exc)
    except (KeyError, ValueError):
        # Fixed message, deliberately: exception text from the store layer is
        # an internal detail (CodeQL stack-trace-exposure class), and the
        # caller needs only the category.
        return error_response(ErrorCode.BAD_PARAMS,
                              "drawing unavailable or malformed request",
                              retryable=False, status_code=400)

    intake, refused = _carry_solar_state(backend, str(tenant_id), drawing_id, int(parent_version), intake)
    if refused is not None:
        return refused
    intake_payload = json.dumps(intake, separators=(",", ":")).encode("utf-8")
    intake_digest = hashlib.sha256(intake_payload).hexdigest()
    host_origin = _HOST_ORIGINS.get(origin)
    tool, source, note = host_origin or ("cad-edit-surface", "cad_edit", "browser edit via the isolated engine worker")
    try:
        with write_loop.drawing_mutation_refusal_guard() as refusal:
            if refusal is not None:
                return _mutation_refused(
                    refusal, surface="drawings.save_edited_version.commit")
            new_v = write_loop._put_bytes_version(
                backend, str(tenant_id), drawing_id, intake_payload,
                parent_version=int(parent_version),
                meta={"tool": tool,
                      "source": source,
                      "source_sha256": actual_digest,
                      "intake_sha256": intake_digest,
                      "note": note},
                holder=holder, fence=fence,
                require_parent_is_head=True)
    except store.CheckoutDenied as exc:
        return _denied(checkout_capability.CapabilityRejected(str(exc)))
    except ValueError as exc:
        # The store's compare-and-set refusal is a plain ValueError. BOTH
        # authorities' shapes are matched (review 20260831-185316 finding 1):
        # the legacy manifest raises "stale parent ..." (da/store.py
        # put_drawing) and the postgres authority raises "stale drawing
        # head: expected ..." (_pg_put) — under LEAF_DRAWING_STORE=postgres
        # a moved head must still answer the documented 409, not a 400.
        if str(exc).startswith(("stale parent", "stale drawing head")):
            # Fixed text: the store's message carries version numbers, which
            # are fine, but a fixed sentence keeps exception internals out of
            # the wire entirely (stack-trace-exposure class).
            return error_response(
                ErrorCode.BAD_PARAMS,
                "stale parent: the named parent_version is no longer the "
                "head; refresh the drawing and re-apply the edit",
                retryable=True, status_code=409)
        return error_response(ErrorCode.BAD_PARAMS,
                              "version write rejected by the store",
                              retryable=False, status_code=400)
    except Exception as exc:  # noqa: BLE001 — persist faults answer typed, never a raw 500
        return error_response(ErrorCode.INTERNAL,
                              f"version persist failed: {type(exc).__name__}",
                              retryable=False, status_code=500)

    # Raw full-fidelity sidecar, AFTER the version committed. A sidecar write
    # failure degrades honestly: the version exists and is viewer-readable
    # (its payload is the intake), only re-edit fidelity is reduced, and the
    # response says so rather than pretending.
    source_stored = True
    try:
        write_loop.publish_edited_source(
            backend, str(tenant_id), drawing_id, new_v, data, intake_payload)
    except Exception:  # noqa: BLE001
        source_stored = False

    if host_origin:
        try:
            tid = str(tenant_id)
            with store.cad_sync_state_guard(backend, tid, drawing_id):
                sync = _read_sync_state(backend, tid, drawing_id)
                if _record_drawing_sync(sync, new_v, "publish"):
                    _write_sync_state(backend, tid, drawing_id, sync)
        except Exception:  # noqa: BLE001 - the drawing version has already committed
            LOGGER.warning("Could not record drawing sync state after CAD Publish")

    view = deps.tenant_echo({
        "drawing_id": drawing_id,
        "new_version": {"drawing_id": drawing_id, "version": new_v,
                        "parent": int(parent_version)},
        "head": new_v,
        "source_sha256": actual_digest,
        "intake_sha256": intake_digest,
        "source_stored": source_stored,
        # Truthful cost receipt: the engine ran in the tenant's browser.
        "cost": {"engine_usd": 0.0, "engine": "client-wasm"},
    }, tenant_id)
    return JSONResponse(status_code=201, content=with_envelope_fields(view))


# W4g-3b: the plan form field is JSON, bounded here before json.loads sees a
# byte. 512 KB is thousands of operations (a browser save is the DIFF of the
# engine document against the head, not the document) and sits under the
# multipart parser's own 1024 KB per-part cap, so this cap is the one that
# answers, with the typed 413, rather than the parser's bare 400.
MAX_PLAN_FORM_BYTES = 512 * 1024


# Default OFF. The operator flips this in the same staging window that
# provisions the mutation Activity. The broker's readiness gate still refuses
# a plan run against an unready Activity regardless of this flag.
def plan_live_leg_enabled() -> bool:
    return os.environ.get("LEAF_PLAN_LIVE_LEG", "").strip() == "1"


@router.post("/api/drawings/{drawing_id}/versions/plan")
def save_plan_version(drawing_id: str,
                      file: UploadFile = File(...),
                      parent_version: int = Form(...),
                      source_digest: str = Form(...),
                      plan: str = Form(...),
                      tenant_id: str = Depends(deps.require_active_tenant),
                      x_checkout_capability: Optional[str] = Header(default=None)) -> Any:
    return save_plan_version_impl(drawing_id, file, parent_version, source_digest, plan,
                                  tenant_id, x_checkout_capability)


def save_plan_version_impl(drawing_id: str, file: Any, parent_version: int, source_digest: str,
                           plan: str, tenant_id: Any, x_checkout_capability: Optional[str], *,
                           project_link: Optional[Dict[str, str]] = None,
                           commit: bool = True) -> Any:
    """The body of POST /versions/plan, callable in-process.

    G15: a project-editor Save commits the same edit here (server/routers/
    project_drawings.py cad-sync). `project_link` is {"workitem_id"} recorded on
    the store version (the project save's request key, so a retry finds it) and
    REQUIRES a pullable plan: every leg that would otherwise drop the plan and
    keep only the DXF refuses instead (422), because a store version AutoCAD
    cannot pull is exactly the G15 defect. The live plan leg (an async job) is
    refused for a project link. `commit=False` runs every validation and returns
    None at the point where the version would be written, so the caller can
    commit the project side between validation and the store write while it
    holds the store lock. Any refusal is returned as the route's response.

    W4g-3b (one head): save a browser edit as a NEW VERSION through the
    commit leg the SERVER picks (operator decision 1, 2026-09-04); the client
    never chooses. The body carries BOTH forms of the edit: the engine's exact
    DXF bytes (digest-bound, the F-3 contract) and the `plan`, the diff of the
    engine document against the head in the frozen mutation contract v2.

      - a DWG-backed head at APS_LIVE=0 takes `commit: "dwg-plan"`: the plan
        is validated against the head's intake, lowered (the same refusals the
        live WorkItem would raise), applied by the mock writer, and the
        applied intake becomes the version payload (run_write_mock's idiom);
      - a DWG-backed head at APS_LIVE=1 with LEAF_PLAN_LIVE_LEG=1 takes the
        live plan leg: validate and lower, bind the DXF to the result, check
        the checkout lease, then submit a job under the caller's checkout
        identity and answer 202; the job carries the receipt;
      - the live leg defaults OFF and takes the DXF sidecar while gated off;
        an over-cap job payload also takes the sidecar before submission,
        and both cases say why in `commit_note`;
      - a head with no DWG source (an intake-backed mock drawing, an earlier
        sidecar version) takes `commit: "dxf-sidecar"`: the F-3 leg verbatim;
      - a plan that names no operation takes the sidecar too (nothing the
        contract could express changed).

    Everything else is the F-3 contract: the integrity half, the single-writer
    gate, the drain fence, compare-and-set on the parent (checked here before
    any work and again by the store under the commit guard), 403/503/409, and
    a truthful cost."""
    blocked = _mutation_gate("drawings.save_plan_version")
    if blocked is not None:
        return blocked
    import store  # da/store.py; importable via write_loop's sys.path setup
    import mutation_plan

    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", drawing_id or ""):
        return error_response(ErrorCode.BAD_PARAMS,
                              "malformed drawing id",
                              retryable=False, status_code=400)
    drawing_id = str(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", drawing_id).group(0))

    if len(plan) > MAX_PLAN_FORM_BYTES:
        return error_response(ErrorCode.BAD_PARAMS,
                              f"plan exceeds the {MAX_PLAN_FORM_BYTES} byte cap",
                              retryable=False, status_code=413)
    try:
        plan_obj = json.loads(plan)
    except ValueError:
        return error_response(ErrorCode.BAD_PARAMS, "plan is not JSON",
                              retryable=False, status_code=400)
    if not isinstance(plan_obj, dict) or not isinstance(plan_obj.get("mutations"), dict):
        return error_response(ErrorCode.BAD_PARAMS,
                              "plan must be an object with a mutations object",
                              retryable=False, status_code=400)
    mutations = plan_obj["mutations"]
    names_an_op = any(
        isinstance(mutations.get(field), list) and mutations.get(field)
        for field in ("added", "removed", "transforms", "set_layer", "set_points",
                      "set_circle", "set_arc", "added_groups", "removed_groups", "block_defs", *mutation_plan.V3_SET_OPS)
    )

    received = _receive_edited_dxf(file, source_digest)
    if isinstance(received, JSONResponse):
        return received
    data, actual_digest, intake = received

    backend = _backend(str(tenant_id))
    try:
        write_loop.ensure_demo_drawing(backend, str(tenant_id), drawing_id)
        holder, fence = _lock_authorization(drawing_id, tenant_id, backend,
                                            x_checkout_capability)
        head_v, vkey = store.resolve_version(backend, str(tenant_id), drawing_id, "head")
        head_source = backend.get(vkey)
    except (checkout_capability.CapabilityRejected,
            checkout_capability.CapabilityUnavailable) as exc:
        return _denied(exc)
    except (KeyError, ValueError):
        return error_response(ErrorCode.BAD_PARAMS,
                              "drawing unavailable or malformed request",
                              retryable=False, status_code=400)
    if int(parent_version) != int(head_v):
        return error_response(
            ErrorCode.BAD_PARAMS,
            "stale parent: the named parent_version is no longer the "
            "head; refresh the drawing and re-apply the edit",
            retryable=True, status_code=409)

    dwg_backed = head_source.startswith(write_loop.DWG_MAGIC)
    if not names_an_op:
        leg, note = "dxf-sidecar", "the plan names no operation; the DXF carries this save"
    elif not dwg_backed:
        leg, note = "dxf-sidecar", "the head has no DWG source; the DXF carries this save"
    elif deps.APS_LIVE and not plan_live_leg_enabled():
        leg, note = "dxf-sidecar", "live plan commit is gated off (LEAF_PLAN_LIVE_LEG); the DXF carries this save"
    elif deps.APS_LIVE:
        leg, note = "dwg-plan-live", "live APS WorkItem; the job carries the receipt"
    else:
        leg, note = "dwg-plan", "mock writer: the plan applied to the head's intake"

    if project_link is not None and names_an_op and leg != "dwg-plan-live":
        # G15: a project save syncs the EDIT, not Studio's DXF. The project version
        # keeps Studio's bytes; the store version is the store head with the plan
        # applied, which is exactly what AutoCAD holds after it pulls the plan. The
        # uploaded DXF may legitimately differ from an AutoCAD-published head in
        # representation (block tables, defaults), so it is not compared here.
        leg, note = "dwg-plan", "project save: the plan applied to the store head"
    solar_carried = leg == "dxf-sidecar"
    if solar_carried:
        # Keep the sidecar leg's existing solar-state refusal precedence before
        # reading the parent's intake for plan validation.
        intake, refused = _carry_solar_state(
            backend, str(tenant_id), drawing_id, int(head_v), intake,
            parent_bytes=head_source)
        if refused is not None:
            return refused

    plan_digest: Optional[str] = None
    plan_bytes: Optional[bytes] = None
    canonical = {}
    required_plan_validation = (leg != "dxf-sidecar" or bool(mutations.get("block_defs"))
                                or project_link is not None)
    if project_link is not None and (leg == "dwg-plan-live" or not names_an_op):
        return error_response(ErrorCode.BAD_PARAMS,
                              "a project save can only sync a non-empty plan on the mock or "
                              f"sidecar leg (leg {leg})",
                              retryable=False, status_code=400)
    try:
        base_digest = write_loop.version_content_sha256(
            backend, str(tenant_id), drawing_id, head_v)
    except Exception:  # Optional replay metadata cannot refuse a save.
        base_digest = None
    base_intake = None
    if required_plan_validation or base_digest is not None:
        try:
            _base_v, base_intake = write_loop.read_intake(
                backend, str(tenant_id), drawing_id, int(head_v))
        except write_loop.ProofStateUnreadable as exc:
            if required_plan_validation:
                return error_response(ErrorCode.INTERNAL, str(exc),
                                      retryable=True, status_code=503)
        except (KeyError, ValueError):
            if required_plan_validation:
                return error_response(ErrorCode.BAD_PARAMS,
                                      "drawing unavailable or malformed request",
                                      retryable=False, status_code=400)
        except Exception:
            if required_plan_validation:
                raise
    if base_intake is not None:
        try:
            if leg == "dxf-sidecar":
                canonical = mutation_plan.validate_mutations(
                    base_intake, mutations, allow_transforms=True, allow_xdata=False,
                    reject_noop=False)
            else:
                canonical = mutation_plan.validate_mutations(
                    base_intake, mutations, allow_transforms=True, allow_xdata=False)
            # The lowering runs here too, so a plan the live WorkItem would
            # refuse (a non-planar polyline, a collinear closed one) is refused
            # on this leg as well, with the same sentence.
            if base_digest is not None or required_plan_validation:
                plan_bytes = mutation_plan.emit_plan(
                    canonical, base_sha256=base_digest or hashlib.sha256(head_source).hexdigest(),
                    base_intake=base_intake)
        except Exception as exc:
            if required_plan_validation:
                if not isinstance(exc, ValueError):
                    raise
                return error_response(ErrorCode.BAD_PARAMS,
                                      f"the edit plan was refused: {exc}",
                                      retryable=False, status_code=422)
            # The sidecar already carries the save. Optional replay metadata
            # must not turn a previously valid DXF save into a refusal.
            canonical = {}
        if plan_bytes is not None:
            stored_plan_digest = mutation_plan.plan_sha256(plan_bytes)
            if leg in ("dwg-plan", "dwg-plan-live") or mutations.get("block_defs"):
                plan_digest = stored_plan_digest

        required_result_comparison = required_plan_validation and (
                leg == "dwg-plan-live" or canonical.get("block_defs")
                or any(e.get("kind") == "MLEADER" for e in canonical.get("added", []))
                or "MULTILEADER" in canonical.get("removed_kinds", {}).values()
                or "mleaders_unsupported" in base_intake
                or "mleaders_unsupported_handles" in base_intake)
        if plan_bytes is not None and (required_result_comparison or leg == "dxf-sidecar"):
            # The client computes the plan from the same entity list it wrote the
            # DXF from, so a mismatch is a client defect. Never commit a plan the
            # bytes beside it contradict.
            def text_entities(entities):
                # Keyed by everything but the words; the words are compared by texts_agree.
                entries = {}
                for entity in entities:
                    point = entity.get("pt") or []
                    xy = [point[index] if index < len(point) else None for index in range(2)]
                    xy = tuple(
                        write_loop._extractor_round(value, 3)
                        if isinstance(value, (int, float)) and not isinstance(value, bool) else value
                        for value in xy)
                    key = (entity.get("kind"),
                           str(entity["handle"]) if entity.get("handle") is not None else None,
                           str(entity["layer"]) if entity.get("layer") is not None else None,
                           *xy)
                    entries.setdefault(key, []).append(entity.get("text"))
                return entries

            def normalized_text(text):
                # Studio's DXF writer spells MTEXT tab codes (^I) as spaces; the intake already
                # collapses whitespace runs.
                return " ".join(text.replace("^I", " ").split()) if isinstance(text, str) else text

            def texts_agree(left, right):
                # The intake caps a text at dxf_intake._TEXT_MAX_CHARS raw characters, so a capped
                # note whose tabs were respelled ends at a different word: there a prefix agrees.
                a, b = normalized_text(left), normalized_text(right)
                if a == b:
                    return True
                if not (isinstance(a, str) and isinstance(b, str)):
                    return False
                import dxf_intake
                capped = max(len(left), len(right)) >= dxf_intake._TEXT_MAX_CHARS
                return capped and min(len(a), len(b)) > 0 and (a.startswith(b) or b.startswith(a))

            def text_entities_agree(upload_rows, base_rows):
                up, base = text_entities(upload_rows), text_entities(base_rows)
                if up.keys() != base.keys():
                    return False
                for key, base_texts in base.items():
                    up_texts = up[key]
                    if len(up_texts) != len(base_texts):
                        return False
                    pending = list(up_texts)
                    for text in base_texts:
                        match = next((i for i, cand in enumerate(pending) if texts_agree(cand, text)), None)
                        if match is None:
                            return False
                        pending.pop(match)
                return True

            try:
                expected_base = copy.deepcopy(base_intake)
                expected_base["dwg"] = drawing_id
                uploaded = copy.deepcopy(intake)
                uploaded["dwg"] = drawing_id
                if "texts" in base_intake and not text_entities_agree(
                    uploaded.get("texts") or [], base_intake.get("texts") or []
                ):
                    raise ValueError("text entities differ from the head")
                quantized_upload = write_loop.quantize_intake_like_extractor(uploaded)
                quantized_base = write_loop.quantize_intake_like_extractor(expected_base)
                named_handles = {str(handle) for handle in canonical.get("removed", [])}
                for operation in ("set_layer", "set_circle", "set_arc", "set_points", "transforms"):
                    named_handles.update(str(entry["handle"]) for entry in canonical.get(operation, []))
                for field in ("circles", "arcs"):
                    head_by_handle = {
                        str(entity["handle"]): entity
                        for entity in quantized_base.get(field) or []
                        if isinstance(entity, dict) and entity.get("handle") is not None
                    }
                    for entity in quantized_upload.get(field) or []:
                        normal = entity.get("nrm", [0.0, 0.0, 1.0])
                        if len(normal) != 3 or any(
                            not abs(value - expected) <= 1e-9
                            for value, expected in zip(normal, [0.0, 0.0, 1.0])
                        ):
                            raise ValueError("an entity lies outside the drawing plane")
                        handle = str(entity.get("handle"))
                        reference = head_by_handle.get(handle)
                        if handle not in named_handles and reference is not None:
                            differs = any(entity.get(key) != reference.get(key) for key in ("layer", "c", "r"))
                            if field == "arcs":
                                differs = differs or any(
                                    write_loop._extractor_round(write_loop._plan_number(entity[key]), 3)
                                    != write_loop._extractor_round(write_loop._plan_number(reference[key]), 3)
                                    for key in ("start_deg", "end_deg")
                                )
                            if differs:
                                raise ValueError("an unchanged entity differs from the head")
                # W4g-7b-3s: an entity the plan does not name in set_color /
                # set_linetype / set_lineweight must keep its 62 / 6 / 370 groups
                # exactly (absent == ByLayer). w4g-7b-03s-c R1: the head's EP
                # block is dense (every field defaulted) while dxf_intake's
                # reading of the uploaded DXF is sparse (no entry at all when
                # none of 62/6/370/420 are present), so both sides go through
                # the same ByLayer/absent default (case-insensitive linetype,
                # rgb as a 3-tuple or None) before comparing, or an untouched
                # entity 422s the instant the EP block ships.
                styled_handles = {str(entry["handle"]) for op in mutation_plan.V3_SET_OPS
                                  for entry in canonical.get(op, [])}
                base_properties = quantized_base.get("properties") or {}
                upload_properties = quantized_upload.get("properties") or {}
                base_entity_handles = {
                    str(entity["handle"]) for field in ("polylines", "circles", "arcs", "inserts")
                    for entity in (quantized_base.get(field) or [])
                    if isinstance(entity, dict) and entity.get("handle")
                }
                for handle in base_entity_handles:
                    if handle in styled_handles or handle in named_handles:
                        continue
                    if not write_loop.unchanged_property_effect_ok(
                            base_properties.get(handle), upload_properties.get(handle)):
                        raise ValueError(f"unchanged entity {handle!r} properties differ from the head")
                if canonical.get("added_groups") or canonical.get("block_defs"):
                    # Uploaded DXF retains the submitted entity handles. Native
                    # output instead supplies CA records from the apply process.
                    quantized_upload["created"] = [
                        {"ordinal": i, "handle": entity["handle"]}
                        for i, entity in enumerate(canonical.get("added", []))]
                properties_note = write_loop.verify_live_mutation_effects(
                    expected_base, quantized_upload, canonical)
                if properties_note and (styled_handles or any(
                        field in entity for entity in canonical.get("added", [])
                        for field in mutation_plan.STYLE_FIELDS)):
                    raise ValueError(properties_note)
            except Exception as exc:
                if leg == "dxf-sidecar" and not required_result_comparison and project_link is None:
                    plan_bytes = None
                    plan_digest = None
                else:
                    if not isinstance(exc, ValueError):
                        raise
                    return error_response(ErrorCode.BAD_PARAMS,
                                          f"the uploaded DXF does not carry the plan's result: {exc}",
                                          retryable=False, status_code=422)

    if base_digest is None:
        # The fallback digest above supports existing integrity refusals only.
        # A stored replay plan must bind the parent's actual content.
        plan_bytes = None
    if project_link is not None and plan_bytes is None:
        return error_response(ErrorCode.INTERNAL,
                              "the drawing store could not bind a pullable plan to this save",
                              retryable=True, status_code=503)

    if leg == "dwg-plan-live":
        co = store.load_manifest(backend, str(tenant_id), drawing_id).get("checkout")
        if store.checkout_active(co):
            remaining = (datetime.fromisoformat(co["expires"])
                         - datetime.now(timezone.utc)).total_seconds()
            if remaining < jobs.job_max_s():
                return error_response(
                    ErrorCode.BAD_PARAMS,
                    f"the edit lock has {int(remaining)} s left, less than a live commit "
                    "may take; refresh the checkout and save again",
                    retryable=True, status_code=409)

        plan = {"drawing_id": drawing_id, "parent_version": int(parent_version),
                "mutations": canonical, "plan_sha256": plan_digest,
                "source_sha256": actual_digest}
        if len(json.dumps(plan, default=str).encode("utf-8")) > jobs.MAX_PARAMS_BYTES:
            leg, note = "dxf-sidecar", "the plan exceeds the job payload cap; the DXF carries this save"
            plan_digest = None
        else:
            try:
                job_id = jobs.submit_plan_job(
                    str(tenant_id), plan, drawing_id,
                    checkout_holder=holder, checkout_fence=fence)
            except HTTPException:
                raise
            except jobs.TenantInflightCapExceeded as exc:
                response = error_response(
                    ErrorCode.QUOTA_EXCEEDED, str(exc), retryable=True, status_code=429)
                return JSONResponse(status_code=429, content={
                    **json.loads(response.body),
                    "quota_kind": "tenant_inflight", "limit": exc.limit, "used": exc.in_flight,
                })
            except Exception as exc:  # noqa: BLE001
                return error_response(ErrorCode.INTERNAL,
                                      f"plan submit failed: {type(exc).__name__}",
                                      retryable=False, status_code=500)
            view = deps.tenant_echo({
                "drawing_id": drawing_id,
                "job_id": job_id,
                "status": "submitted",
                "commit": "dwg-plan",
                "commit_note": note,
                "parent": int(parent_version),
                "plan_sha256": plan_digest,
                "source_sha256": actual_digest,
                "source_stored": False,
                "cost": {"engine": "aps-workitem", "engine_usd": None},
            }, tenant_id)
            return JSONResponse(status_code=202, content=with_envelope_fields(view))

    if leg == "dwg-plan":
        try:
            new_intake = write_loop.apply_mutations(base_intake, canonical)
        except ValueError as exc:
            return error_response(ErrorCode.BAD_PARAMS,
                                  f"the edit plan could not be applied: {exc}",
                                  retryable=False, status_code=422)
        payload = json.dumps(new_intake, separators=(",", ":")).encode("utf-8")
        intake_digest = hashlib.sha256(payload).hexdigest()
        meta = {"tool": jobs.PLAN_TOOL_NAME, "source": "cad_edit",
                "plan_sha256": plan_digest,
                "source_sha256": actual_digest,
                "intake_sha256": intake_digest,
                "note": "browser edit plan, mock writer (intake payload)"}
        cost = {"engine_usd": 0.0, "engine": "mock-writer"}
    else:
        if not solar_carried:
            intake, refused = _carry_solar_state(backend, str(tenant_id), drawing_id, int(head_v), intake,
                                                 parent_bytes=head_source)
            if refused is not None:
                return refused
        payload = json.dumps(intake, separators=(",", ":")).encode("utf-8")
        intake_digest = hashlib.sha256(payload).hexdigest()
        meta = {"tool": "cad-edit-surface", "source": "cad_edit",
                "source_sha256": actual_digest,
                "intake_sha256": intake_digest,
                "note": "browser edit via the isolated engine worker"}
        cost = {"engine_usd": 0.0, "engine": "client-wasm"}

    if project_link is not None:
        meta["workitem_id"] = project_link["workitem_id"]
    if not commit:
        return None

    source_stored = False
    source_attempted = False

    def prepare_applied_sidecar(version):
        # G15: a project sync's version is the store head with the plan applied
        # (no browser DXF). AutoCAD Pull needs the version's result digest, which
        # GET .../plan reads from the edited-source sidecar, so publish the DXF of
        # the applied intake as that sidecar before the plan binds. False drops the
        # plan, and cad-sync then reports STORE_PLAN_MISSING instead of "synced".
        try:
            import intake_dxf
            write_loop.publish_edited_source(
                backend, str(tenant_id), drawing_id, version,
                intake_dxf.intake_to_dxf(new_intake), payload)
        except Exception:  # noqa: BLE001 - reported through the dropped plan
            return False
        return True

    def prepare_sidecar_plan(version):
        nonlocal source_stored, source_attempted
        source_attempted = True
        try:
            write_loop.publish_edited_source(
                backend, str(tenant_id), drawing_id, version, data, payload)
        except Exception:  # noqa: BLE001 - preserve the sidecar save's nonfatal failure
            return False
        source_stored = True
        return True

    try:
        with write_loop.drawing_mutation_refusal_guard() as refusal:
            if refusal is not None:
                return _mutation_refused(
                    refusal, surface="drawings.save_plan_version.commit")
            new_v = write_loop._put_bytes_version(
                backend, str(tenant_id), drawing_id, payload,
                parent_version=int(parent_version),
                meta=meta, holder=holder, fence=fence,
                require_parent_is_head=True,
                mutation_plan_bytes=plan_bytes,
                prepare_mutation_plan=(prepare_sidecar_plan if leg == "dxf-sidecar"
                                       else prepare_applied_sidecar
                                       if project_link is not None and leg == "dwg-plan" else None))
    except store.CheckoutDenied as exc:
        return _denied(checkout_capability.CapabilityRejected(str(exc)))
    except ValueError as exc:
        if str(exc).startswith(("stale parent", "stale drawing head")):
            return error_response(
                ErrorCode.BAD_PARAMS,
                "stale parent: the named parent_version is no longer the "
                "head; refresh the drawing and re-apply the edit",
                retryable=True, status_code=409)
        return error_response(ErrorCode.BAD_PARAMS,
                              "version write rejected by the store",
                              retryable=False, status_code=400)
    except Exception as exc:  # noqa: BLE001 — persist faults answer typed, never a raw 500
        return error_response(ErrorCode.INTERNAL,
                              f"version persist failed: {type(exc).__name__}",
                              retryable=False, status_code=500)

    # The sidecar leg keeps the raw full-fidelity DXF beside the version (F-3);
    # the plan leg's version is the applied intake, which the engine reopens
    # through the synthesizer, so no sidecar is stored for it.
    if leg == "dxf-sidecar" and not source_attempted:
        source_stored = True
        try:
            write_loop.publish_edited_source(
                backend, str(tenant_id), drawing_id, new_v, data, payload)
        except Exception:  # noqa: BLE001
            source_stored = False

    view = deps.tenant_echo({
        "drawing_id": drawing_id,
        "new_version": {"drawing_id": drawing_id, "version": new_v,
                        "parent": int(parent_version)},
        "head": new_v,
        "commit": leg,
        "commit_note": note,
        "plan_sha256": plan_digest,
        "source_sha256": actual_digest,
        "intake_sha256": intake_digest,
        "source_stored": source_stored,
        "cost": cost,
    }, tenant_id)
    return JSONResponse(status_code=201, content=with_envelope_fields(view))


# --------------------------------------------------------------------------- #
# Single-writer checkout lock — the MUTATING half (§14)
#
# GET /versions surfaces the lock read-only (the "someone else is editing" chip).
# These two routes let a holder TAKE and RELEASE it, reusing the da/store.py
# primitives (acquire_checkout / release_checkout) unchanged — the lock lives in
# the SAME per-tenant manifest the versions/intake/undo routes read, and the
# demo drawing bootstraps identically (ensure_demo_drawing).
#
# SEMANTICS (from da/store.py, not reimplemented here):
#   * The lock is keyed per (tenant, drawing); `holder` is the session identity
#     (defaults to the requesting tenant/session). A DIFFERENT holder on the same
#     tenant+drawing conflicts — that is the single-writer guarantee. Two distinct
#     TENANTS have separate manifests and never collide (correct isolation).
#   * An EXPIRED lock (expires <= now) is free — re-acquirable by anyone.
#   * A read-tool run never consults this lock, so a held lock cannot block reads.
#
# WHAT PROVES OWNERSHIP (checkout_capability.py). `holder` is a DISPLAY label and
# is published by GET /versions, so it can only ever say who the UI should name,
# never who the caller is. Acquiring mints an opaque capability bound to the
# tenant, the AUTHENTICATED subject, the drawing and the lock generation; that
# token — never the holder — is what releasing, refreshing, undo, redo and a
# `drawing.write` run require. So a same-tenant session that reads the holder off
# /versions learns a name and gains nothing.
# --------------------------------------------------------------------------- #
DEFAULT_CHECKOUT_TTL_S = 3600            # 1h working lease (sane default)
MAX_CHECKOUT_TTL_S = 86_400             # 24h hard cap so a forgotten lock always expires


class CheckoutRequest(BaseModel):
    """Optional POST body for taking the lock. Both fields default: `holder` to the
    requesting tenant/session id, `ttl_s` to DEFAULT_CHECKOUT_TTL_S.

    `holder` is a DISPLAY LABEL — what the UI shows in its "locked by X" chip. It
    is not, and must not be read as, a claim of identity: the caller picks it, and
    GET /versions publishes it. What the caller gets back for having taken the
    lock is the opaque `checkout_capability`, and that is the only thing any
    mutating route accepts as proof of ownership.
    """
    holder: Optional[str] = Field(default=None, max_length=200)
    ttl_s: Optional[float] = Field(default=None, gt=0, le=MAX_CHECKOUT_TTL_S)


@router.post("/api/drawings/{drawing_id}/checkout")
def acquire_checkout_route(drawing_id: str, req: Optional[CheckoutRequest] = None,
                           tenant_id: str = Depends(deps.require_active_tenant),
                           x_checkout_capability: Optional[str] = Header(default=None)) -> Any:
    """Take the single-writer lock, and mint the capability that proves it.

    §10-enveloped `{drawing_id, acquired: true, holder, checkout_capability,
    checkout:{holder, acquired, expires}}` on success. KEEP THE
    `checkout_capability`: it is issued once, to this caller, and it is what
    DELETE .../checkout, undo, redo and a `drawing.write` run all require. It is
    not recoverable from any read — that is the point — so losing it means waiting
    out the lease.

    REFRESHING a live lease now requires presenting the current capability in
    `X-Checkout-Capability`, and the refreshed lease gets a NEW one (the old
    generation stops verifying). Naming the holder used to be enough, which was
    this hole from the other end: session B could read A's holder off GET
    /versions, "refresh" A's lock as A, and be handed authority over it. An active
    lock with no valid capability -> HTTP 409 not-acquired `{acquired: false,
    locked_by, checkout, error}` — the same answer a second holder always got, so
    the UI's "locked by X" path is unchanged.

    An unlocked or EXPIRED lock is granted to anyone, capability or not (the
    store's rule everywhere else: a forgotten lease must not wedge a drawing).
    Same 404 pattern as the other routes for an unknown drawing (the well-known
    `demo` bootstraps on first use at APS_LIVE=0)."""
    blocked = _mutation_gate("drawings.acquire_checkout")
    if blocked is not None:
        return blocked
    import store  # da/store.py; importable via write_loop's sys.path setup

    backend = _backend(str(tenant_id))
    try:
        write_loop.ensure_demo_drawing(backend, str(tenant_id), drawing_id)
    except (KeyError, ValueError) as exc:
        return error_response(ErrorCode.BAD_PARAMS, f"drawing unavailable: {exc}",
                              retryable=False, status_code=404)

    holder = (req.holder if req else None) or str(tenant_id)
    ttl_s = (req.ttl_s if req and req.ttl_s is not None else None) or DEFAULT_CHECKOUT_TTL_S
    import assistant_run_lease

    if assistant_run_lease.is_reserved_holder(holder):
        # Only the app stamps run leases; the terminal release keys on the label.
        return error_response(
            ErrorCode.BAD_PARAMS,
            f"holder label prefix {assistant_run_lease.HOLDER_PREFIX!r} is reserved",
            retryable=False, status_code=400)

    # The shared cutover fence is held across the whole acquire. `_mutation_gate`
    # above is the deployment default; this is the LIVE drain, so a cutover that
    # starts after that check still cannot be crossed by this request.
    with write_loop.drawing_mutation_refusal_guard() as refusal:
        if refusal is not None:
            return _mutation_refused(
                refusal, surface="drawings.acquire_checkout.commit")

        # A refresh needs the CURRENT generation, and only a valid capability yields
        # one. A caller without it gets expected_fence=None, which `strict_owner`
        # refuses against any live lease — so an unprovable refresh comes back as the
        # ordinary 409 conflict below rather than silently taking the lock over.
        prior = store.load_manifest(backend, str(tenant_id), drawing_id).get("checkout")
        expected_fence: Optional[int] = None
        if store.checkout_active(prior):
            try:
                _, expected_fence = checkout_capability.verify(
                    x_checkout_capability, tenant_id, drawing_id, prior)
            except checkout_capability.CapabilityUnavailable as exc:
                return _denied(exc)
            except checkout_capability.CapabilityRejected:
                expected_fence = None

        # Refuse a deployment that could not mint BEFORE taking the lock. Doing it
        # after would leave an active lease with no capability ever issued, which
        # nobody can then release or write — a server misconfiguration turning into
        # a locked drawing for the whole TTL.
        try:
            checkout_capability.ensure_mintable(tenant_id, drawing_id)
        except checkout_capability.CapabilityUnavailable as exc:
            return _denied(exc)

        try:
            # The generation comes back from the acquire ITSELF. Re-reading the
            # manifest to find one would ask what is current now, not what this call
            # wrote: with a short ttl_s this lease can already have lapsed and
            # another session acquired, and minting against that generation would
            # hand this caller a valid capability for someone else's lease.
            granted_fence = store.acquire_checkout_fence(
                backend, str(tenant_id), drawing_id, holder, ttl_s,
                expected_fence=expected_fence, strict_owner=True)
        except store.CheckoutParamError as exc:
            # ONLY the input faults: a reserved holder (store.ANONYMOUS_HOLDER, the
            # id a run with no `holder` presents) and a non-positive ttl. Answer 400
            # with the reason; without this the error escaped as a 500, which reads
            # as a server fault and tells the caller nothing about what to send.
            #
            # Deliberately NOT a bare `except ValueError`: acquire_checkout also
            # decodes the stored manifest, and a corrupt one raises JSONDecodeError,
            # which IS a ValueError. Catching broadly would blame the caller for
            # damaged storage and hide a real fault behind a 400 nobody can act on.
            return error_response(ErrorCode.BAD_PARAMS, str(exc), retryable=False,
                                  status_code=400)
        acquired = granted_fence is not None
    m = store.load_manifest(backend, str(tenant_id), drawing_id)
    co = m.get("checkout")

    if not acquired:
        # A LIVE lease the caller could not prove it owns (an absent or expired lock
        # would have returned True). Return the CURRENT lock so the frontend can show
        # who holds it, with a §10 error object for strict consumers (BAD_PARAMS is
        # the frozen-enum stand-in for a retryable conflict).
        cur = co or {}
        body = with_envelope_fields(deps.tenant_echo({
            "drawing_id": drawing_id,
            "acquired": False,
            "locked_by": cur.get("holder"),
            "checkout": _checkout_view(co),
            "error": error_obj(
                ErrorCode.BAD_PARAMS,
                f"checkout locked by {cur.get('holder')!r} until {cur.get('expires')}",
                retryable=True),
        }, tenant_id))
        return JSONResponse(status_code=409, content=body)

    try:
        capability = checkout_capability.mint(
            tenant_id, drawing_id, int(granted_fence))
    except checkout_capability.CapabilityUnavailable as exc:
        return _denied(exc)

    view = deps.tenant_echo({
        "drawing_id": drawing_id,
        "acquired": True,
        "holder": holder,
        # Issued ONCE, to this caller. Never readable from GET /versions, never
        # persisted into a job record, never echoed anywhere else.
        "checkout_capability": capability,
        "checkout": _checkout_view(co),
    }, tenant_id)
    return with_envelope_fields(view)


@router.delete("/api/drawings/{drawing_id}/checkout")
def release_checkout_route(drawing_id: str,
                           tenant_id: str = Depends(deps.require_active_tenant),
                           x_checkout_capability: Optional[str] = Header(default=None)) -> Any:
    """Release the single-writer lock. Only a caller that can PROVE it holds the
    active lease may release it — `X-Checkout-Capability`, from the acquire
    response. Without a valid one → HTTP 403, lock left intact.

    The `?holder=` query parameter this route used to authorize with is GONE. It
    was a public string (GET /versions publishes it), so it proved nothing: anyone
    on the tenant could read the holder and release someone else's lock. Releasing
    when nothing is held (or the lock already expired) is still an idempotent 200
    with the cleared state and needs no capability. §10-enveloped
    `{drawing_id, released, checkout: null}`."""
    blocked = _mutation_gate("drawings.release_checkout")
    if blocked is not None:
        return blocked
    import store  # da/store.py; importable via write_loop's sys.path setup

    backend = _backend(str(tenant_id))
    try:
        write_loop.ensure_demo_drawing(backend, str(tenant_id), drawing_id)
    except (KeyError, ValueError) as exc:
        return error_response(ErrorCode.BAD_PARAMS, f"drawing unavailable: {exc}",
                              retryable=False, status_code=404)
    try:
        holder, fence = _lock_authorization(drawing_id, tenant_id, backend,
                                            x_checkout_capability)
    except (checkout_capability.CapabilityRejected,
            checkout_capability.CapabilityUnavailable) as exc:
        return _denied(exc)
    except KeyError as exc:
        # Do not catch ValueError here. JSONDecodeError inherits from it, and
        # damaged storage is a server fault rather than a missing drawing.
        return error_response(ErrorCode.BAD_PARAMS, f"drawing unavailable: {exc}",
                              retryable=False, status_code=404)

    # Held across the release for the same reason as the acquire: a drain that
    # starts after `_mutation_gate` must not be crossed by an in-flight clear.
    with write_loop.drawing_mutation_refusal_guard() as refusal:
        if refusal is not None:
            return _mutation_refused(
                refusal, surface="drawings.release_checkout.commit")
        if fence is None:
            # Nothing ACTIVE to release: idempotent. An expired lock is cleared (the
            # store grants those to anyone), an absent one reports released=False.
            released = store.release_checkout(backend, str(tenant_id), drawing_id)
        else:
            # Release by PROVEN generation, not by holder label, so the clear cannot
            # land on a different lease that started since the check above.
            released = store.release_checkout(backend, str(tenant_id), drawing_id,
                                              holder=holder, expected_fence=fence)

    m2 = store.load_manifest(backend, str(tenant_id), drawing_id)
    view = deps.tenant_echo({
        "drawing_id": drawing_id,
        "released": bool(released),
        "checkout": _checkout_view(m2.get("checkout")),
    }, tenant_id)
    return with_envelope_fields(view)
