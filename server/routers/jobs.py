"""
Async job spine endpoints (CONTRACT-ADDENDUM section 7) — this session's lane.

POST /api/run                -> HTTP 202 {job_id, status:"submitted"}  (async, <200ms)
POST /api/run?wait=1         -> blocks; returns the final section-3 envelope (back-compat)
GET  /api/jobs/{job_id}      -> durable job record (result/error when terminal)
GET  /api/jobs/{job_id}/stream -> SSE status transitions until terminal
GET  /api/jobs?tenant_id=&limit= -> recent jobs (reconnect-after-tab-close)
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Dict, Literal, Optional, Tuple

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

import checkout_capability
import catalog
import deps
from demo_actor import DemoActorRefused, DemoActorUnavailable, is_demo_context, resolve_demo_actor, require_demo_project
import entitlements
import entity_scope
import investor_demo
import jobs
import write_loop
import product_capability_availability as capability_catalog
import customization_service
import solar_authored_graph
import solar_project_admission
from solar_design_graph import GraphValidationError
from text_match import text_matches
from envelopes import DEFAULT_HTTP_STATUS, ErrorCode, error_obj, error_response, with_envelope_fields

def _nonfinite_param(value, path="params"):
    """Return the path of the first number that JSON transport cannot encode."""
    if isinstance(value, float) and not math.isfinite(value):
        return path
    if isinstance(value, (dict, list)):
        items = value.items() if isinstance(value, dict) else enumerate(value)
        for key, child in items:
            invalid = _nonfinite_param(child, f"{path}/{key}")
            if invalid:
                return invalid
    return None


try:  # APS domain metrics (CloudWatch EMF); best-effort, optional — mirrors jobs.py
    import emf_metrics
except Exception:  # pragma: no cover
    emf_metrics = None  # type: ignore[assignment]

router = APIRouter()


def _emit_submit_latency(ms: float, aps_live: Any, tenant_id: Any,
                         tool: Any, job_id: Any) -> None:
    """Best-effort SubmitLatency emission. The emitter already swallows its own
    failures; this wrapper covers the import being absent, so observability can
    never turn a successful 202 into a 500.

    It does NOT cover the call site's own argument expressions, which Python
    evaluates before this function is entered. Keep them incapable of raising
    (they are today: a module constant, a str(), a dict .get(), and a local)."""
    if emf_metrics is None:
        return
    try:
        emf_metrics.emit_submit_latency(
            ms, aps_live=aps_live, tenant_id=tenant_id, tool=tool, job_id=job_id)
    except Exception:  # noqa: BLE001 - metrics must never break a submitted job
        pass


def _store():
    """da/store.py, imported lazily — same pattern as routers/drawings.py. The
    module is on sys.path via write_loop's setup, which importing `jobs` above
    has already performed, so this cannot run before the path is prepared."""
    import store

    return store


PLATFORM_CONTRACT_VERSION = "leaf.platform.v1alpha1"
AUTOFILL_TOOL = "string-autofill-opt"

# The one capability this backend can measure today. Named from the catalog, not
# hand-typed: a typo in a capability id is invisible at runtime, because the
# console's validator simply never matches and the capability shows locked
# forever with nothing reporting why. That is the whole reason the catalog exists.
SOLVE_CAPABILITY = "drawing.solve.strings"

# Catalog entitlement name -> the entitlement-policy capability that grants it.
#
# These are two different vocabularies and they do NOT fully overlap. The policy
# (server/entitlements.py CAPABILITIES) speaks of run_read/run_write/solve/build;
# the catalog speaks of run_read/run/solve/review/author. Only `run_read` and
# `solve` exist on both sides.
#
# Mapping the rest would mean INVENTING policy semantics — deciding whether
# "run an approved tool" is run_read or run_write, or which policy key grants
# "review" — and an entitlement is a security boundary, not a naming convenience.
# So the unmapped names deny, which is the same answer `entitlements_for().get()`
# already gives for an absent key, and `_UNMAPPED_ENTITLEMENTS` records that the
# denial is a DECISION rather than an oversight. A test pins both sets, so adding
# a catalog capability with a new entitlement name fails loudly here instead of
# silently resolving to "not entitled" forever.
_ENTITLEMENT_POLICY_KEY = {
    "run_read": "run_read",
    "solve": "solve",
    # `author` -> `build` is not a guess, it is the mapping this server already
    # enforces: `customization_service.stage` (the tool-authoring path) gates on
    # `entitlements_for(tier).get("build")`, and the policy's own denial message
    # for `build` reads "does not include authoring new tools (Build)". Leaving it
    # unmapped denied `tool.author.company` to demo, self_hosted and hosted_pro,
    # every one of which has `build: True` and can in fact author — the projection
    # would have contradicted the enforcement.
    "author": "build",
}
# `run` and `review` genuinely have no counterpart. `run` could be run_read or
# run_write depending on the tool, and no policy capability corresponds to
# `review` at all. Picking one would be inventing a security boundary.
_UNMAPPED_ENTITLEMENTS = frozenset({"run", "review"})


def _entitled_by_capability(policy: Dict[str, bool]) -> Dict[str, bool]:
    """Resolve each catalog capability's entitlement from the tier policy.

    Fail closed twice over: an entitlement name with no policy mapping denies,
    and a mapped name absent from the policy denies (the policy's own rule is
    that only an explicit `true` grants).
    """
    resolved: Dict[str, bool] = {}
    for entry in capability_catalog.PRODUCT_CAPABILITIES:
        if not entry.declares_entitlement:
            continue
        granted = True
        for name in entry.entitlements:
            key = _ENTITLEMENT_POLICY_KEY.get(name)
            if key is None or policy.get(key) is not True:
                granted = False
                break
        resolved[entry.id] = granted
    return resolved


def _measured_solve_availability(health: Optional[Dict[str, Any]],
                                 now: datetime) -> Dict[str, Any]:
    """Today's hand-built availability, unchanged in substance, now handed to the
    catalog as a MEASUREMENT rather than emitted directly.

    A heartbeat proves a connected runtime, not the staging G1A gate, so this
    still refuses to claim `shipping`. What changes is who arbitrates: the
    catalog validates this payload against the same rules the console applies,
    so a malformed or already-expired lease becomes a locked capability carrying
    `live_availability_rejected_by_contract_validator` instead of being emitted
    and then silently swallowed by the browser.
    """
    # AN EXPIRED LEASE IS AN OFFLINE WORKER, NOT AN INTEGRATOR DEFECT. The
    # heartbeat query admits a row on `observed_at >= now - 15s` INCLUSIVELY, and
    # the lease this builds runs `observed + 15s`, so a row at the edge of that
    # window yields an `expiresAt` that is already in the past. Handing that to
    # the catalog got it refused as `live_availability_rejected_by_contract_validator`
    # — a reason that means "the integrator emitted something malformed" and would
    # send whoever read it hunting a wiring bug that does not exist. Ordinary lease
    # expiry is the `canonical_worker_offline` case, so classify it here where the
    # freshness is actually known.
    if health:
        lease_expiry = (datetime.fromisoformat(str(health["observed_at"]))
                        + timedelta(seconds=capability_catalog.LEASE_TTL_SECONDS))
        if lease_expiry <= now:
            health = None
    observed = str(health["observed_at"]) if health else now.isoformat()
    expires = ((datetime.fromisoformat(observed) if health else now)
               + timedelta(seconds=capability_catalog.LEASE_TTL_SECONDS)).isoformat()
    evidence = []
    if health:
        evidence_payload = {"tool": AUTOFILL_TOOL, "runtime": health["runtime"],
                            "sourceRevision": health["source_revision"],
                            "sourceSha256": health["source_sha256"],
                            "observedAt": observed}
        digest = hashlib.sha256(json.dumps(
            evidence_payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        evidence = [{"kind": "observability", "uri": "urn:leaf:runtime:autofill-worker",
                     "verifiedAt": observed,
                     "digest": {"algorithm": "sha256", "value": digest}}]
    return {
        "contractVersion": PLATFORM_CONTRACT_VERSION,
        "authority": "leaf-platform-registry",
        "productCapability": SOLVE_CAPABILITY,
        "implementationState": "implemented",
        "runtimeState": "degraded" if health else "unavailable",
        # A heartbeat proves a connected runtime, not the staging G1A gate.  Do
        # not elevate the customer surface to shipping until a durable gate
        # attestation exists and is checked here.
        "state": "connected_degraded" if health else "failed_retryable",
        "observedAt": observed,
        "expiresAt": expires,
        "reasonCode": "staging_gate_unverified" if health else "canonical_worker_offline",
        "evidence": evidence,
        **({"fallback": {"mode": "read_only", "provenanceRequired": True}}
           if health else {}),
    }


class SolveContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    frame_ref: str = Field(min_length=1, max_length=256, strict=True)
    expected_rev: int = Field(ge=0, strict=True)
    phase: Literal["initial", "background"] = "initial"


class RunRequest(BaseModel):
    tool: str
    params: Dict[str, Any] = {}
    dwg: str = "rooftop_demo"
    dwg_version: Optional[int] = None  # None -> head (unchanged default); pin to a
    solve_context: Optional[SolveContext] = None
    proposal_job_id: Any = None
    catalog_digest: Optional[str] = None
    expected_drawing_head: Optional[int] = None
    catalog_commit: Optional[str] = None
    effective_catalog_digest: Optional[str] = None
    tool_manifest_sha256: Optional[str] = None
    # specific immutable drawing version (da/store.py resolve_version) otherwise.
    #
    # SINGLE-WRITER IDENTITY IS NOT A BODY FIELD. `holder`/`fence` used to live
    # here, and a caller could choose both. That was the hole: GET /versions
    # publishes the current holder and used to publish its fence, so any
    # same-tenant session could read the pair and present it to publish under
    # someone else's lease. Pydantic drops unknown fields, so a client still
    # sending them is not rejected — its run is simply UNNAMED, which the store
    # refuses against every active lock (`store.ANONYMOUS_HOLDER`). That is the
    # right failure: a client that has not been issued a capability has not
    # proven anything.
    #
    # The identity now arrives as the opaque `X-Checkout-Capability` header
    # (server/checkout_capability.py), which the route exchanges for the
    # manifest's own (holder, fence) before submitting. Header, not body, so the
    # credential is never persisted into the durable job record and never
    # forwarded to the broker — only the pair it proves is.


class TerminalCallback(BaseModel):
    """Broker/worker terminal delivery. Replays are safe by job fingerprint."""
    worker_id: str
    status: str
    result: Optional[Dict[str, Any]] = None
    error: Optional[Dict[str, Any]] = None
    provenance: Dict[str, Any]


def _with_client_delivery(rec):
    """Stamp terminal CAD result delivery and enrich only the served copy."""
    provenance = rec.get("provenance")
    if (rec.get("status") not in jobs.TERMINAL
            or not isinstance(provenance, dict)
            or not isinstance(provenance.get("cad_timing"), dict)):
        return rec
    stamp = jobs.record_first_delivery(rec["job_id"])
    served = dict(rec)
    served["provenance"] = dict(provenance)
    served["provenance"]["cad_timing"] = write_loop.apply_client_delivery(
        provenance["cad_timing"], rec.get("finished_at"), stamp)
    result = rec.get("result")
    execution = result.get("execution_provenance") if isinstance(result, dict) else None
    if isinstance(execution, dict) and "cad_timing" in execution:
        served["result"] = dict(result)
        served["result"]["execution_provenance"] = dict(execution)
        served["result"]["execution_provenance"]["cad_timing"] = write_loop.apply_client_delivery(
            execution["cad_timing"], rec.get("finished_at"), stamp)
    return served


def _record_body(rec: Dict[str, Any]) -> Dict[str, Any]:
    """Job record -> response body. Top-level `error` is the JOB's error (null
    unless failed); degraded_mode comes from the result envelope when present.

    On a quota_exceeded error, also HOIST quota_kind/tier/limit/used from the
    error object to the top level of the body (frontend api.js/ResultPanel read
    them there, not nested under `error`) so the UI can disambiguate the daily
    run-count quota from the USD spend-cap quota without reaching into `error`.
    """
    body = dict(rec)
    result = rec.get("result") or {}
    body["degraded_mode"] = bool(result.get("degraded_mode", False))
    error = rec.get("error")
    if isinstance(error, dict) and error.get("error_code") == "quota_exceeded":
        for key in ("quota_kind", "tier", "limit", "used"):
            if key in error:
                body[key] = error[key]
    return body


_LIST_SUMMARY_DROP = ("result", "params", "provenance", "execution_context")


def _summary_body(rec: Dict[str, Any]) -> Dict[str, Any]:
    body = _record_body(rec)
    result = rec.get("result")
    if not body.get("cost") and isinstance(result, dict) and "cost" in result:
        body["cost"] = result["cost"]
    for key in _LIST_SUMMARY_DROP:
        body.pop(key, None)
    return body


def _job_for_tenant(job_id: str, tenant_id: str) -> Optional[Dict[str, Any]]:
    legacy = jobs.get_job(job_id)
    if legacy is not None:
        return legacy if legacy.get("tenant_id") == str(tenant_id) else None
    if jobs.job_store_mode() == "postgres":
        linked = jobs._pg_store.linked_capability_job(job_id, str(tenant_id))
        if linked is not None:
            return linked
    return jobs.platform_link.get_canonical_job(job_id, str(tenant_id),
        **({"strict": True} if is_demo_context(tenant_id) else {}))


def _capability_access(rec, tenant, *, write=False, binding=None, bound_tenant_id=None,
                       verify_project_read=False):
    """Authorize with the verified caller and stored project on every observation."""
    access_options = {"binding": binding} if binding is not None else {}
    actor = resolve_demo_actor(tenant)
    if actor is not None:
        if rec is None:
            raise DemoActorRefused()
        if (rec.get("tenant_id") != actor.server_tenant
                or str(rec.get("org_id")) != str(actor.org_id)
                or str(rec.get("project_id")) != str(actor.project_id)):
            raise DemoActorRefused()
        jobs.platform_link.require_project_access(tenant, actor.project_id, write=write)
    if rec is None:
        return
    context = rec.get("execution_context")
    schema = context.get("schema") if isinstance(context, dict) else None
    if schema == "leaf.solar-project-graph-job.v1" or (
        verify_project_read and schema == "leaf.project-read-job.v1"
    ):
        if (not isinstance(tenant, deps.TenantContext) or not tenant.subject
                or rec.get("tenant_id") != (bound_tenant_id if bound_tenant_id is not None
                                             else _bound_tenant_id(tenant))
                or (actor is None and rec.get("org_id") != rec.get("tenant_id"))):
            raise LookupError("job unavailable")
        org_id = uuid.UUID(str(rec.get("org_id")))
        project_id = uuid.UUID(str(rec.get("project_id")))
        org = jobs.platform_link.require_project_access(tenant, project_id, write=write,
                                                       **access_options)
        if str(org) != str(org_id):
            raise LookupError("job unavailable")
        return
    kinds = [key for key in ("capability_provenance", "completion_provenance") if key in rec]
    if not kinds:
        return
    if len(kinds) != 1:
        raise ValueError("conflicting campaign job provenance")
    if kinds[0] == "completion_provenance":
        from campaign_transform_job import validate_context
    else:
        from campaign_capability_job import validate_context
    context = validate_context(rec[kinds[0]])
    if (not isinstance(tenant, deps.TenantContext) or not tenant.subject
            or rec.get("tenant_id") != (bound_tenant_id if bound_tenant_id is not None
                                         else _bound_tenant_id(tenant))
            or rec.get("tenant_id") != context["tenant_id"]
            or rec.get("org_id") != context["org_id"]
            or rec.get("project_id") != context["project_id"]
            or rec.get("tool") != context["tool_name"]):
        raise LookupError("job unavailable")
    org = jobs.platform_link.require_project_access(tenant, rec["project_id"], write=write,
                                                   **access_options)
    if str(org) != rec["org_id"]:
        raise LookupError("job unavailable")


def _access_error(rec, tenant, job_id, *, write=False, binding=None, bound_tenant_id=None,
                  verify_project_read=False):
    try:
        options = ({"binding": binding, "bound_tenant_id": bound_tenant_id}
                   if binding is not None else {})
        _capability_access(rec, tenant, write=write,
                           verify_project_read=verify_project_read, **options)
    except DemoActorRefused:
        return _demo_refusal()
    except DemoActorUnavailable:
        return error_response(ErrorCode.INTERNAL, "job store unavailable",
                              retryable=True, status_code=503)
    except jobs.platform_link.ProjectSessionForbidden:
        return error_response(ErrorCode.BAD_PARAMS, "project access forbidden",
                              retryable=False, status_code=403)
    except (LookupError, ValueError):
        return error_response(ErrorCode.BAD_PARAMS, f"unknown job_id: {job_id}",
                              retryable=False, status_code=404)
    except Exception:
        if not is_demo_context(tenant):
            raise
        return error_response(ErrorCode.INTERNAL, "job store unavailable",
                              retryable=True, status_code=503)
    return None


def _demo_refusal():
    response = error_response(ErrorCode.FORBIDDEN, "Demo actor unavailable",
                              retryable=False, status_code=403)
    body = json.loads(response.body)
    body["error"]["reason_code"] = "demo_actor_refused"
    return JSONResponse(status_code=403, content=body)


def _demo_observation(job_id, tenant, *, write=False, missing_is_404=False):
    """Keep lookup failures distinct from a missing or foreign job's refusal."""
    try:
        resolve_demo_actor(tenant)
        rec = _job_for_tenant(job_id, tenant)
    except DemoActorRefused:
        return None, _demo_refusal()
    except Exception:
        return None, error_response(ErrorCode.INTERNAL, "job store unavailable",
                                    retryable=True, status_code=503)
    if rec is None and missing_is_404:
        return None, error_response(
            ErrorCode.BAD_PARAMS, f"unknown job_id: {job_id}",
            retryable=False, status_code=404)
    return rec, _access_error(rec, tenant, job_id, write=write)


def _catalog_digest_matches(candidate, current):
    """Fails closed on any digest text: one that is not the current digest never matches."""
    return text_matches(candidate, current)


def _project_solar_admission(tool, tenant, req, org_header, project_header,
                             authorization, checkout_header, *, idempotency_key, preview,
                             expected_intake_sha256=None):
    """Share transport pins between exact catalog previews and submissions."""
    digest = deps.catalog_tool_digest(tool)
    if not _catalog_digest_matches(req.catalog_digest, digest):
        return error_response(
            ErrorCode.BAD_PARAMS,
            "catalog tool changed or confirmation digest is missing; refresh tools and confirm again",
            retryable=False, tool=req.tool, status_code=409)
    if req.dwg_version is not None:
        return error_response(ErrorCode.BAD_PARAMS,
            "dwg_version applies to the legacy path; canonical runs pin by version UUID in dwg",
            retryable=False, status_code=409)
    if req.expected_drawing_head is not None:
        return error_response(ErrorCode.BAD_PARAMS,
            "expected_drawing_head applies only to legacy versioned drawings",
            retryable=False, status_code=409)
    if req.tool_manifest_sha256 is not None and req.tool_manifest_sha256 != digest:
        return error_response(ErrorCode.BAD_PARAMS,
            "tool manifest changed after approval; refresh tools and confirm again",
            retryable=False, status_code=409)
    defaults = tool.get("default_params")
    drawing_id = req.params.get("drawing_id")
    if "drawing_id" not in req.params and isinstance(defaults, dict):
        drawing_id = defaults.get("drawing_id")
    auth = authorization if isinstance(authorization, str) else None
    checkout = checkout_header if isinstance(checkout_header, str) else None
    if checkout_header is not None and not isinstance(checkout_header, str):
        from project_checkout_custody import DelegatedCheckout
        if isinstance(checkout_header, DelegatedCheckout):
            checkout = checkout_header
    result = solar_project_admission.project_tool_admission(
        tool, tenant,
        org_header=org_header if isinstance(org_header, str) else None,
        project_header=project_header if isinstance(project_header, str) else None,
        authorization=auth,
        input_version_id=req.dwg, drawing_id=drawing_id, params=req.params,
        catalog_digest=req.catalog_digest,
        idempotency_key=idempotency_key if isinstance(idempotency_key, str) else None,
        checkout_capability=checkout,
        **({"expected_intake_sha256": expected_intake_sha256}
           if expected_intake_sha256 is not None else {}),
        preview=preview, **({"proposal_job_id": req.proposal_job_id}
                          if req.tool == "solar-commit-solve" else {}),
        **({"solve_context": req.solve_context.model_dump()}
                          if req.solve_context is not None else {}))
    return JSONResponse(status_code=result["status_code"], content=result["content"])


def _wait_project_solar(submitted, tenant):
    """A queued graph job remains submitted when the observation deadline passes."""
    job_id = json.loads(submitted.body)["job_id"]
    deadline = time.time() + jobs.job_max_s() + 30
    while True:
        if is_demo_context(tenant):
            rec, denied = _demo_observation(job_id, tenant)
            if denied is not None:
                return denied
        else:
            rec = _job_for_tenant(job_id, _bound_tenant_id(tenant))
        if rec is None:
            return error_response(ErrorCode.INTERNAL, "job record vanished", retryable=False)
        denied = _access_error(rec, tenant, job_id)
        if denied is not None:
            return denied
        if rec["status"] == "complete":
            return JSONResponse(status_code=200, content=rec["result"])
        if rec["status"] in jobs.TERMINAL:
            env = jobs.failed_envelope_from(rec)
            code = env["error"]["error_code"]
            return JSONResponse(status_code=DEFAULT_HTTP_STATUS.get(code, 500), content=env)
        if time.time() >= deadline:
            return submitted
        time.sleep(0.1)


def _active_binding_tenant(tenant: Any) -> Optional[str]:
    if is_demo_context(tenant):
        return str(tenant)
    import trial_actor
    if trial_actor.is_trial_context(tenant):
        try:
            actor = trial_actor.resolve_trial_actor(tenant)
        except (trial_actor.TrialActorRefused, trial_actor.TrialActorUnavailable):
            return None
        return str(actor.org_id) if actor is not None else None
    if deps.auth_live() and isinstance(tenant, deps.TenantContext) and tenant.subject:
        binding = jobs.platform_link.platform_store().resolve_active_identity_binding(
            "auth0", tenant.subject)
        if binding is not None:
            return str(binding.platform_tenant_id)
    return None


def _bound_tenant_id(tenant: Any) -> str:
    """Prefer the active server-owned platform binding over stale JWT org claims."""
    return _active_binding_tenant(tenant) or str(tenant)


def _legacy_drawing_head(tenant_id: str, drawing_id: str) -> int:
    """Read the current legacy drawing head for an optimistic write check."""
    import store
    import write_loop

    backend = write_loop.backend_for_tenant(
        tenant_id,
        aps_live=False,
        da=None,
    )
    write_loop.ensure_demo_drawing(backend, tenant_id, drawing_id)
    manifest = store.load_manifest(backend, tenant_id, drawing_id)
    return int(manifest["head"])


def _canonical_tenant_id(tenant: Any, context: Dict[str, Any]) -> str:
    """Bind JWT tenant/org claims to the server-owned platform identity."""
    actor = resolve_demo_actor(tenant)
    if actor is not None:
        require_demo_project(actor, context.get("project_id"))
        if str(context.get("org_id")) != str(actor.org_id):
            raise DemoActorRefused()
        return actor.server_tenant
    canonical = str(context["org_id"])
    if deps.auth_live():
        if not isinstance(tenant, deps.TenantContext) \
                or _active_binding_tenant(tenant) != canonical:
            raise ValueError(
                "verified subject must match the active platform identity binding")
    return canonical if context.get("authority_mode") == "postgres_canonical" else str(tenant)


def _is_project_read_tool(tool):
    """Admit only explicit generic drawing reads, outside specialized adapters."""
    caps = tool.get("capabilities")
    return (
        isinstance(caps, list) and bool(caps)
        and all(cap == "drawing.read" for cap in caps)
        and entitlements.tool_required_capability(tool) == "run_read"
        and not write_loop.is_write_tool(tool)
        and not tool.get("canonical_only")
        and "solar" not in tool and "graph_input" not in tool
        and tool.get("name") not in capability_catalog.SOLAR_CAPABILITIES
        and capability_catalog.capability_adapter(tool.get("name")) is None
    )


def _resolve_project_read_context(tenant, headers, req, params):
    """Bind a catalog read to verified identity and an exact canonical version."""
    import solar_project_context

    org_header, project_header = headers
    binding = jobs.platform_link.resolve_caller_binding(tenant)
    if binding is None:
        raise jobs.platform_link.ProjectSessionForbidden()
    org_id = uuid.UUID(str(binding.platform_tenant_id))
    actor = resolve_demo_actor(tenant)
    if actor is not None:
        require_demo_project(actor, project_header)
        if org_header is not None and str(org_header) != str(actor.org_id):
            raise DemoActorRefused()
    if org_header is not None and uuid.UUID(str(org_header)) != org_id:
        raise ValueError("project context does not belong to the verified platform tenant")
    project_id = uuid.UUID(str(project_header))
    authority = jobs.platform_link.resolve_project_authority(org_id, project_id)
    execution_tenant = _canonical_tenant_id(tenant, authority)
    if execution_tenant != str(tenant):
        raise ValueError("catalog tenant does not match the verified platform identity binding")
    jobs.platform_link.require_project_access(tenant, project_id, write=False, binding=binding)
    if req.dwg_version is not None:
        raise ValueError(
            "dwg_version applies to the legacy path; canonical runs pin by version UUID in dwg")
    if req.expected_drawing_head is not None:
        raise ValueError("expected_drawing_head applies only to legacy versioned drawings")
    try:
        version_id = uuid.UUID(req.dwg)
    except (ValueError, AttributeError):
        raise ValueError("a canonical drawing version UUID is required") from None
    drawing_id = None
    if "drawing_id" in params:
        try:
            drawing_id = uuid.UUID(str(params["drawing_id"]))
        except (ValueError, AttributeError):
            solar_project_context.refuse("INVALID_BINDING")
    return solar_project_context.resolve_context(
        tenant, project_id, version_id, drawing_id=drawing_id, write=False)


def _run_project_read(tool, tenant, headers, req, params, *, persist=False,
                      idempotency_key=None, selected_binding=None):
    import solar_project_context
    import tool_loader
    from routers import project_drawings

    try:
        context = _resolve_project_read_context(tenant, headers, req, params)
        if selected_binding is not None and (
            str(context.binding.organization_id) != selected_binding["organization_id"]
            or str(context.binding.project_id) != selected_binding["project_id"]
            or str(context.binding.drawing_id) != selected_binding["drawing_id"]
            or str(context.binding.input_version_id) != selected_binding["input_version_id"]
            or context.intake_sha256 != selected_binding["intake_sha256"]
        ):
            raise ValueError("selected project execution context changed")
        org_id = context.binding.organization_id
        jobs.platform_link.platform_store()
        import leaf_platform.entitlements as platform_entitlements
        denial, _org = platform_entitlements.stored_job_entitlement_verdict(org_id, "extract")
        if denial is not None:
            return denial
    except DemoActorRefused:
        return _demo_refusal()
    except DemoActorUnavailable:
        return project_drawings._dispatch(lambda: solar_project_context.refuse("STORE_UNAVAILABLE"))
    except jobs.platform_link.ProjectSessionForbidden:
        return error_response(ErrorCode.FORBIDDEN, "project access denied",
                              retryable=False, status_code=403)
    except (jobs.platform_link.ProjectAuthorityNotFound, LookupError):
        return project_drawings._dispatch(lambda: solar_project_context.refuse("CONTEXT_NOT_FOUND"))
    except solar_project_context.ProjectContextError as exc:
        if exc.reason_code == "SIP_R1_PROJECT_FORBIDDEN":
            return error_response(ErrorCode.FORBIDDEN, "project access denied",
                                  retryable=False, status_code=403)
        def refusal():
            raise exc
        return project_drawings._dispatch(refusal)
    except ValueError as exc:
        message = str(exc)
        return error_response(ErrorCode.BAD_PARAMS, message, retryable=False,
                              status_code=400 if "required" in message else 409)
    except Exception:
        return project_drawings._dispatch(lambda: solar_project_context.refuse("STORE_UNAVAILABLE"))
    import project_drawing_editor

    def execute_read():
        intake = context.intake
        if tool.get("engine_op") in {"revision_panel_moves", "viewport_panel_revision_comparison"}:
            from authored_revision_panel_moves import bind_project_parent
            intake = bind_project_parent(tenant, context)
        # The project request also carries the drawing selector for binding and
        # idempotency. A closed tool schema can exclude it from its own inputs.
        schema = tool.get("params") or {}
        tool_params = params
        if ("drawing_id" in params and schema.get("additionalProperties") is False
                and "drawing_id" not in schema.get("properties", {})
                and not schema.get("patternProperties")):
            tool_params = {key: value for key, value in params.items() if key != "drawing_id"}
        return tool_loader.run_tool_dynamic(
            tool, intake, tool_params, aps_live=False, da=None,
            tenant_id=str(tenant) if is_demo_context(tenant) else str(org_id))

    try:
        if persist:
            record = jobs.platform_link.run_project_read_job(
                tenant, context, {**tool, "catalog_digest": req.catalog_digest},
                params, idempotency_key, execute_read)
            return JSONResponse(status_code=202, content=record, headers={"Cache-Control": "no-store"})
        env = execute_read()
    except jobs.platform_link.CanonicalEntitlementDenied as exc:
        return exc.response
    except jobs.platform_link.ProjectSessionForbidden:
        return error_response(ErrorCode.FORBIDDEN, "project access denied",
                              retryable=False, status_code=403)
    except solar_project_context.ProjectContextError as exc:
        def refusal():
            raise exc
        return project_drawings._dispatch(refusal)
    except project_drawing_editor.EditorError as exc:
        return JSONResponse(status_code=exc.status, content=with_envelope_fields({
            "error": error_obj(ErrorCode.BAD_PARAMS, exc.code, retryable=exc.retryable),
            "reason_code": exc.code,
        }), headers={"Cache-Control": "no-store"})
    except ValueError as exc:
        return error_response(ErrorCode.BAD_PARAMS, str(exc), retryable=False,
                              status_code=400 if "required" in str(exc) else 409)
    except Exception:
        return project_drawings._dispatch(lambda: solar_project_context.refuse("STORE_UNAVAILABLE"))
    body = {
        key: env[key]
        for key in (
            "ok", "tool", "version", "result", "overlay", "timing_ms",
            "cost", "error", "degraded_mode", "execution_provenance", "executed_code_digest",
        )
        if key in env
    }
    binding = context.binding
    body["project_context"] = {
        "organization_id": str(binding.organization_id),
        "project_id": str(binding.project_id), "drawing_id": str(binding.drawing_id),
        "input_version_id": str(binding.input_version_id),
        "intake_sha256": context.intake_sha256,
    }
    status = 200 if body.get("ok") else DEFAULT_HTTP_STATUS.get(
        (body.get("error") or {}).get("error_code"), 500)
    if (body.get("error") or {}).get("reason_code") == "LAYER_NOT_FOUND":
        status = 404
    return JSONResponse(status_code=status, content=body, headers={"Cache-Control": "no-store"})


def _is_project_write_tool(tool, tenant=None, source=None):
    """A drawing.write tool with a project producer: a registered server-owned builtin,
    or (only with a tenant and its winning catalog tier) an eligible tenant-repo
    authored tool. With tenant None this is exactly the builtin-only predicate."""
    import project_drawing_write
    if project_drawing_write.producer_entry(tool) is not None:
        return True
    return tenant is not None and project_drawing_write.authored_entry(
        tool, str(tenant), source) is not None


def _run_project_write(tool, tenant, headers, req, params, *, idempotency_key, capability,
                       tool_source=None):
    """Reviewed project write: one confirmation commits one immutable project version."""
    import project_drawing_editor
    import project_drawing_write
    import solar_project_context
    from routers import project_drawings

    try:
        # Same verified identity, org header, demo actor and exact-version binding as reads.
        context = _resolve_project_read_context(tenant, headers, req, params)
        binding = context.binding
        committed = project_drawing_write.commit(
            tenant, binding.project_id, binding.drawing_id, binding.input_version_id,
            tool, params, catalog_digest=req.catalog_digest,
            idempotency_key=idempotency_key, capability=capability,
            tool_source=tool_source)
    except project_drawing_write.ProducerRefused as exc:
        return JSONResponse(status_code=exc.status, content=with_envelope_fields({
            "error": error_obj(ErrorCode.BAD_PARAMS, exc.code, retryable=False),
            "reason_code": exc.code,
        }), headers={"Cache-Control": "no-store"})
    except project_drawing_editor.EditorError as exc:
        return JSONResponse(status_code=exc.status, content=with_envelope_fields({
            "error": error_obj(ErrorCode.BAD_PARAMS, exc.code, retryable=exc.retryable),
            "reason_code": exc.code,
        }), headers={"Cache-Control": "no-store"})
    except DemoActorRefused:
        return _demo_refusal()
    except jobs.platform_link.ProjectSessionForbidden:
        return error_response(ErrorCode.FORBIDDEN, "project access denied",
                              retryable=False, status_code=403)
    except (jobs.platform_link.ProjectAuthorityNotFound, LookupError):
        return project_drawings._dispatch(lambda: solar_project_context.refuse("CONTEXT_NOT_FOUND"))
    except solar_project_context.ProjectContextError as exc:
        if exc.reason_code == "SIP_R1_PROJECT_FORBIDDEN":
            return error_response(ErrorCode.FORBIDDEN, "project access denied",
                                  retryable=False, status_code=403)
        def refusal():
            raise exc
        return project_drawings._dispatch(refusal)
    except ValueError as exc:
        message = str(exc)
        return error_response(ErrorCode.BAD_PARAMS, message, retryable=False,
                              status_code=400 if "required" in message else 409)
    except Exception:
        return project_drawings._dispatch(lambda: solar_project_context.refuse("STORE_UNAVAILABLE"))
    receipt = committed["receipt"]
    body = {
        "ok": True, "tool": tool["name"], "version": receipt["drawing_version"],
        "result": committed["result"], "overlay": committed["overlay"],
        "producer": committed["producer"],
        "project_context": {
            "organization_id": receipt["organization_id"], "project_id": receipt["project_id"],
            "drawing_id": receipt["drawing_id"], "input_version_id": receipt["parent_version_id"],
            "intake_sha256": committed["producer"]["input_intake_sha256"],
        },
    }
    return JSONResponse(status_code=200, content=body, headers={"Cache-Control": "no-store"})


def _assistant_run_lease_eligible(tenant_id: Any, session_id: Optional[str],
                                  turn_id: Optional[str],
                                  idempotency_key: Optional[str]) -> bool:
    """Only a FRESH conversational run from the verified back-edge gets a lease.

    The turn authority was already resolved to the turn's own subject by
    `deps.backedge_run_identity` at the top of the route. A direct caller keeps
    taking its own checkout through POST /api/drawings/{id}/checkout. An
    idempotent replay may name a job that already finished, which would never
    release a new lease, so it keeps the existing refusal.
    """
    if not (isinstance(session_id, str) and session_id
            and isinstance(turn_id, str) and turn_id):
        return False
    if isinstance(idempotency_key, str) and idempotency_key:
        return False
    if not deps.auth_live():
        return True
    return (isinstance(tenant_id, deps.TenantContext)
            and getattr(tenant_id, "backedge", False) is True
            and bool(getattr(tenant_id, "subject", None)))


def _take_assistant_run_lease(store: Any, backend: Any, tenant_id: Any,
                              drawing_id: str):
    """Take a run-scoped lease or return the refusal to send. Never steals one."""
    import assistant_run_lease

    def refusal(status_code: int, message: str, reason: str, *, retryable: bool):
        return JSONResponse(status_code=status_code, content=with_envelope_fields({
            "error": error_obj(ErrorCode.FORBIDDEN if status_code == 403 else ErrorCode.BAD_PARAMS,
                               message, retryable=retryable),
            "reason_code": reason,
        }))

    try:
        with write_loop.drawing_mutation_refusal_guard() as blocked:
            if blocked is not None:
                return JSONResponse(status_code=503, content=write_loop.mutation_refusal_envelope(
                    blocked, error_code=ErrorCode.INTERNAL))
            lease = assistant_run_lease.acquire(store, backend, str(tenant_id), drawing_id)
    except (KeyError, ValueError, TypeError, OSError, RuntimeError):
        return refusal(409, "drawing checkout state unavailable; reopen the drawing and try again",
                       "checkout_unavailable", retryable=True)
    if lease is None:
        holder = None
        try:
            holder = (store.load_manifest(backend, str(tenant_id), drawing_id)
                      .get("checkout") or {}).get("holder")
        except Exception:  # noqa: BLE001 - the label is display only
            holder = None
        who = f" by {holder!r}" if isinstance(holder, str) and holder else ""
        return refusal(
            409,
            f"drawing is checked out{who}; release the edit lock (or wait for it to expire), "
            "then run the tool again",
            "checkout_held", retryable=True)
    return lease


def _release_assistant_run_lease(tenant_id: Any, lease) -> None:
    """Release a lease no job owns. Never raises; the lease TTL is the backstop."""
    import assistant_run_lease

    store, backend, drawing_id, holder, fence = lease
    assistant_run_lease.release(store, backend, str(tenant_id), drawing_id, holder, fence)


def _checkout_identity(tenant_id: Any, drawing_id: str,
                       capability: Optional[str]) -> Tuple[str, Optional[int]]:
    """Exchange the presented capability for the (holder, fence) the write path
    carries. Never trusts anything the caller named.

    Returns `(ANONYMOUS_HOLDER, None)` when the drawing has no ACTIVE checkout or
    when its state cannot be read at all: the run then publishes freely on an
    unlocked drawing and is refused against any live lease, which is the
    fail-closed answer for a caller that has proven nothing.
    A local graph commit is the exception: it requires a held checkout.

    A REJECTED capability is deliberately not an error here. The gate that
    matters runs in the store, under the row lock, at the moment of publish
    (`da/store.py put_drawing`), and a read tool with a stale header must not be
    blocked by a lock it never consults. Presenting a bad capability therefore
    lands the caller in exactly the unnamed case: refused against any active
    lock, allowed on an unlocked drawing.
    """
    store = _store()
    anonymous = str(store.ANONYMOUS_HOLDER)
    try:
        backend = write_loop.backend_for_tenant(str(tenant_id), aps_live=False, da=None)
        co = store.load_manifest(backend, str(tenant_id), drawing_id).get("checkout")
        if not store.checkout_active(co):
            return anonymous, None
        holder, fence = checkout_capability.verify(
            capability, tenant_id, drawing_id, co)
    except Exception:  # noqa: BLE001 - unreadable state or a bad capability -> unnamed
        return anonymous, None
    return holder, fence


@router.post("/api/run")
def run(req: RunRequest, wait: int = 0, persist: int = 0,
        tenant_id: Any = Depends(deps.require_tenant),
        x_org_id: Optional[str] = Header(default=None),
        x_project_id: Optional[str] = Header(default=None),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
        authorization: Optional[str] = Header(default=None),
        x_checkout_capability: Optional[str] = Header(default=None),
        authority_session_id: Optional[str] = Header(
            default=None, alias="X-Authority-Session-Id"),
        authority_turn_id: Optional[str] = Header(
            default=None, alias="X-Authority-Turn-Id"),
        x_xbench_solver_fault: Optional[str] = Header(default=None, alias="X-XBench-Solver-Fault"),
        prefer: Optional[str] = Header(default=None)):
    """Submit a tool run as a durable background job (202), or block with ?wait=1.

    OPTIONAL project context: when the caller sends BOTH ``X-Org-Id`` and
    ``X-Project-Id``, the run is additionally recorded as a canonical platform
    Job (best-effort, env-gated — see server/platform_link.py). Absent either
    header the behaviour is byte-identical to before.

    SINGLE-WRITER: a `drawing.write` run publishes a version, so it must prove it
    owns the drawing's checkout. `X-Checkout-Capability` (from POST
    /api/drawings/{id}/checkout) is exchanged HERE for the manifest's own
    (holder, fence), and only that pair travels on to the broker and the store.
    No capability, or a stale one, means the run is unnamed and is refused
    against any active lock.
    """
    # SUBMIT-LATENCY CLOCK (emf SubmitLatency, emitted just before the 202).
    # Authority resolution is part of submission and belongs inside this clock.
    submit_t0 = time.perf_counter()
    resolved_tenant = deps.backedge_run_identity(
        tenant_id, authority_session_id, authority_turn_id
    )
    if resolved_tenant is None:
        return error_response(
            ErrorCode.FORBIDDEN,
            "active same-account turn authority is required for conversational runs",
            retryable=False,
            status_code=403,
        )
    tenant_id = resolved_tenant

    session_id = authority_session_id if isinstance(authority_session_id, str) else None
    turn_id = authority_turn_id if isinstance(authority_turn_id, str) else None
    import xbench_solver_fault
    fault_mode = x_xbench_solver_fault if isinstance(x_xbench_solver_fault, str) else None
    if fault_mode is not None:
        try:
            xbench_solver_fault.validate(fault_mode)
            if (not deps.auth_live() or session_id is not None or turn_id is not None
                    or not capability_catalog.is_cloud_proposal(
                        deps.find_tool(req.tool, str(tenant_id)) or {})
                    or not isinstance(x_org_id, str) or not isinstance(x_project_id, str)):
                raise GraphValidationError("XBENCH_SOLVER_FAULT_SCOPE_REQUIRED")
        except GraphValidationError as exc:
            body = with_envelope_fields({"ok": False, "error": error_obj(
                ErrorCode.FORBIDDEN, "The staging solver fault for this solve is unavailable.",
                retryable=False)})
            body["error"].update(reason_code=exc.code,
                                 next_action="Use an authenticated staging project solve.")
            return JSONResponse(status_code=403, content=body)
    binding = None
    if session_id is not None or turn_id is not None:
        if session_id is None or turn_id is None:
            return error_response(
                ErrorCode.FORBIDDEN,
                "active same-account turn authority is required for conversational runs",
                retryable=False, status_code=403,
            )
        try:
            binding = entity_scope.resolve_turn_binding(
                session_id, turn_id, str(tenant_id))
        except entity_scope.ScopeError as exc:
            if exc.status_code == 409:
                return JSONResponse(status_code=409, content=with_envelope_fields({
                    "error": error_obj(ErrorCode.BAD_PARAMS,
                                       "invalid stored entity_scope; request a new approval",
                                       retryable=False),
                    "reason_code": "entity_scope_invalid",
                }))
            return error_response(
                ErrorCode.FORBIDDEN,
                "active same-account turn authority is required for conversational runs",
                retryable=False, status_code=403,
            )

    # Started at the first statement of the body so it covers every unit of work
    # this handler does to turn a request into a job_id. It does NOT cover the
    # ASGI/dependency prologue that ran before the body (deps.require_tenant and
    # request-body parsing), so the number is a floor on the request's server
    # time, not the whole of it. That is the honest boundary available without a
    # middleware, and the work it misses is fixed-cost: a regression in what this
    # contract is about — resolution, gating, and the durable insert below — is
    # inside the window.
    # TENANT-SCOPED resolution (wave 4): resolve the tool from the REQUESTING tenant's
    # catalog (globals + that tenant's own repo tools). A tool authored by another
    # tenant is not in this tenant's catalog -> UNKNOWN_TOOL, so it can never be run
    # cross-tenant. The tenant_id then threads jobs -> broker -> tool_loader so entry
    # resolution + execution read the same tenant's repo.
    tool = deps.find_tool(req.tool, str(tenant_id))
    tool_source = None
    try:
        effective_rows = deps.effective_tools_with_provenance(str(tenant_id))
    except (deps.ToolCatalogProvenanceError, deps.ToolCatalogCollisionError):
        # Keep the ordinary catalog available, but fail closed to non-live
        # execution when the winning row's authority cannot be established.
        pass
    else:
        match = next(
            ((row, source) for row, source in effective_rows
             if row.get("name") == req.tool),
            None,
        )
        if match is not None and tool == match[0]:
            tool_source = match[1]
    if (req.solve_context is not None and
            capability_catalog.capability_adapter(req.tool) != capability_catalog.CLOUD_PROPOSAL_ADAPTER):
        return error_response(ErrorCode.BAD_PARAMS, "solve_context requires a cloud proposal",
                              retryable=False, status_code=400)
    from solar_proposal_candidate import requires_candidate, resolve_proposal
    if "proposal_job_id" in req.model_fields_set and not requires_candidate(tool or {}):
        return error_response(ErrorCode.BAD_PARAMS, "proposal_job_id requires a proposal candidate input",
                              retryable=False, status_code=400)
    if tool is None:
        return error_response(ErrorCode.UNKNOWN_TOOL, f"unknown tool: {req.tool}",
                              retryable=False, tool=req.tool)
    tool_view = deps.catalog_tool_view(tool)
    current_catalog_digest = tool_view["catalog_digest"]
    if not _catalog_digest_matches(req.catalog_digest, current_catalog_digest):
        return error_response(
            ErrorCode.BAD_PARAMS,
            "catalog tool changed or confirmation digest is missing; refresh tools and confirm again",
            retryable=False, tool=req.tool, status_code=409,
        )

    def scoped_project_refusal():
        return JSONResponse(status_code=403, content=with_envelope_fields({
            "error": error_obj(ErrorCode.FORBIDDEN, entity_scope.SCOPED_MUTATION_MESSAGE,
                               retryable=False),
            "reason_code": entity_scope.SCOPED_MUTATION_REASON,
        }))

    # Preserve the existing entity-scope refusal before resolving new project custody.
    if binding is not None and (
        (tool.get("name") in capability_catalog.SOLAR_CAPABILITIES
         and capability_catalog.capability_adapter(tool.get("name")) != capability_catalog.CLOUD_PROPOSAL_ADAPTER)
        or tool.get("canonical_only")
        or x_org_id is not None or x_project_id is not None
    ):
        return scoped_project_refusal()

    selected_binding = None
    delegated_checkout = None
    selected_project_write = False
    selected_solve = (capability_catalog.capability_adapter(tool.get("name"))
                      == capability_catalog.CLOUD_PROPOSAL_ADAPTER)
    if session_id is not None and (selected_solve or any(
        cap in ("drawing.read", "drawing.write") for cap in tool.get("capabilities", [])
    )):
        import project_execution_context
        try:
            selected_binding = project_execution_context.resolve_turn_binding(
                session_id, turn_id, tenant_id)
        except project_execution_context.ContextError as exc:
            return JSONResponse(status_code=exc.status_code, content=with_envelope_fields({
                "error": error_obj(
                    ErrorCode.FORBIDDEN if exc.status_code == 403 else ErrorCode.BAD_PARAMS,
                    exc.code, retryable=False),
                "reason_code": exc.code,
            }))
        if selected_binding is not None:
            if binding is not None:
                return scoped_project_refusal()
            selected_project_write = (not selected_solve and "drawing.write" in tool.get("capabilities", [])
                                      and _is_project_write_tool(tool, tenant_id, tool_source))
            selected_custodied = not _is_project_read_tool(tool)
            if selected_custodied and ((not selected_solve
                    and "drawing.write" not in tool.get("capabilities", []))
                    or (not selected_project_write and solar_project_admission._trusted(tool)[1] is not None)):
                return error_response(ErrorCode.BAD_PARAMS,
                    "selected project execution requires a trusted canonical Solar tool",
                    retryable=False, status_code=409)
            if (req.dwg not in (selected_binding["drawing_id"], selected_binding["input_version_id"])
                    or (isinstance(x_project_id, str)
                        and x_project_id != selected_binding["project_id"])
                    or (isinstance(x_org_id, str)
                        and x_org_id != selected_binding["organization_id"])):
                return error_response(ErrorCode.BAD_PARAMS, "selected project drawing conflicts with request",
                                      retryable=False, status_code=409)
            if selected_custodied:
                if not selected_project_write and not solar_project_admission.project_runs_enabled():
                    return JSONResponse(status_code=409, content=solar_project_admission._refusal(
                        "project_execution_disabled")["content"])
                supplied_drawing = req.params.get("drawing_id")
                if supplied_drawing is not None and supplied_drawing != selected_binding["drawing_id"]:
                    return error_response(ErrorCode.BAD_PARAMS, "selected project drawing conflicts with request",
                                          retryable=False, status_code=409)
                try:
                    if not all((req.catalog_commit, req.effective_catalog_digest,
                                req.tool_manifest_sha256)):
                        raise ValueError("execution approval is missing exact catalog generation pins")
                    if not text_matches(req.tool_manifest_sha256, current_catalog_digest):
                        raise ValueError("tool manifest changed after approval; refresh tools and confirm again")
                    current_pin = (customization_service.effective_catalog_pin(str(tenant_id))
                                   or deps.base_catalog_pin(deps.all_tools(str(tenant_id))))
                    if not (text_matches(req.catalog_commit, current_pin["catalog_commit"])
                            and text_matches(req.effective_catalog_digest,
                                             current_pin["effective_catalog_digest"])):
                        raise ValueError("effective catalog changed after approval; refresh tools and confirm again")
                    if req.dwg_version is not None or req.expected_drawing_head is not None:
                        import solar_project_context as project_context
                        current = project_context.resolve_context(tenant_id,
                            uuid.UUID(selected_binding["project_id"]),
                            uuid.UUID(selected_binding["input_version_id"]),
                            drawing_id=uuid.UUID(selected_binding["drawing_id"]), write=True)
                        # These legacy pins identify the approved immutable input.
                        # New submissions enforce head at canonical admission;
                        # stored idempotent jobs remain replayable after publication.
                        if (current.intake_sha256 != selected_binding["intake_sha256"]
                                or any(pin is not None and pin != current.binding.version.seq
                                       for pin in (req.dwg_version, req.expected_drawing_head))):
                            raise ValueError("approved drawing version does not match selected project head")
                except ValueError as exc:
                    return error_response(ErrorCode.BAD_PARAMS, str(exc), retryable=False, status_code=409)
                except Exception:
                    return error_response(ErrorCode.BAD_PARAMS, "selected project context unavailable",
                                          retryable=False, status_code=409)
                import project_checkout_custody
                if not selected_project_write:
                    try:
                        delegated_checkout = project_checkout_custody.resolve_for_turn(
                            tenant_id, session_id, turn_id, tool=req.tool, params=req.params,
                            catalog_pins={key: getattr(req, key) for key in (
                                "catalog_digest", "catalog_commit", "effective_catalog_digest",
                                "tool_manifest_sha256")}, input_binding=selected_binding,
                            run_extras={key: value for key, value in {
                                "solve_context": req.solve_context.model_dump()
                                    if req.solve_context is not None else None,
                                "proposal_job_id": req.proposal_job_id,
                            }.items() if value is not None})
                        if not isinstance(delegated_checkout, project_checkout_custody.DelegatedCheckout):
                            raise project_checkout_custody.CustodyError("checkout_custody_required", 403)
                        if isinstance(idempotency_key, str) and idempotency_key != delegated_checkout.idempotency_key:
                            return error_response(ErrorCode.BAD_PARAMS, "checkout custody idempotency conflict",
                                                  retryable=False, status_code=409)
                        idempotency_key = delegated_checkout.idempotency_key
                    except project_checkout_custody.CustodyError as exc:
                        return JSONResponse(status_code=exc.status_code, content=with_envelope_fields({
                            "error": error_obj(ErrorCode.FORBIDDEN if exc.status_code == 403
                                               else ErrorCode.BAD_PARAMS, exc.code, retryable=False),
                            "reason_code": exc.code,
                        }))
            x_org_id = selected_binding["organization_id"]
            x_project_id = selected_binding["project_id"]
            # Legacy integer pins cannot substitute for the stored selected UUID.
            req = req.model_copy(update={"dwg": selected_binding["input_version_id"],
                                         "dwg_version": None, "expected_drawing_head": None})

    if (solar_project_admission.project_runs_enabled()
            and (isinstance(x_org_id, str) or isinstance(x_project_id, str))
            and tool.get("name") in capability_catalog.SOLAR_CAPABILITIES):
        with xbench_solver_fault.request_mode(fault_mode):
            response = _project_solar_admission(
                tool, tenant_id, req, x_org_id, x_project_id, authorization,
                delegated_checkout if delegated_checkout is not None else x_checkout_capability,
                idempotency_key=idempotency_key, preview=False,
                **({"expected_intake_sha256": selected_binding["intake_sha256"]}
                   if delegated_checkout is not None else {}))
        if wait and response.status_code == 202:
            return _wait_project_solar(response, tenant_id)
        return response

    if fault_mode is not None:
        return error_response(ErrorCode.FORBIDDEN,
            "The staging solver fault requires the canonical project solve route.",
            retryable=False, status_code=403)

    # ENTITLEMENT GATE (§17): the tenant's tier must grant the capability this tool needs
    # (run_write for a drawing.write tool, else run_read). Enforced HERE in the execution
    # chain — before job submission, on BOTH the async and ?wait=1 paths — so it cannot be
    # bypassed by the UI. Off-auth/demo tier grants everything (friction-free).
    required = entitlements.tool_required_capability(tool)
    tier = entitlements.resolve_tool_tier(tenant_id, required)
    roles, elevated = entitlements.resolve_roles(tenant_id)
    try:
        allowed = entitlements.entitlements_for(tier, roles, elevated).get(required, False)
    except entitlements.EntitlementsError:
        # Present-but-untrustworthy policy file: refuse with the structured
        # 503, never an unstructured 500 (and never an allow).
        return entitlements.policy_unavailable_response(required, tier)
    if not allowed:
        response = entitlements.entitlement_denied_response(required, tier)
        availability = entitlements.w1_tool_availability(
            tool, tenant_id, (req.params or {}).get("drawing_id") or req.dwg,
            project_id=x_project_id, version=req.dwg_version if req.dwg_version is not None else "head")
        if availability is not None:
            return JSONResponse(status_code=response.status_code, content={
                **json.loads(response.body), "availability": availability,
                "reason_code": "entitlement_required",
            })
        return response

    # merge authored default_params under caller params
    params = dict(tool.get("default_params", {}))
    params.update(req.params or {})
    invalid = _nonfinite_param(params)
    if invalid:
        return error_response(ErrorCode.BAD_PARAMS, f"{invalid} must be a finite number.",
                              retryable=False, status_code=400)

    if isinstance(x_project_id, str) and x_project_id and _is_project_read_tool(tool):
        return _run_project_read(
            tool, tenant_id, (x_org_id, x_project_id), req, params,
            persist=persist == 1 or selected_binding is not None or (
                isinstance(prefer, str) and "respond-async" in {item.strip().lower() for item in prefer.split(",")}
            ),
            idempotency_key=idempotency_key, selected_binding=selected_binding)

    if (isinstance(x_project_id, str) and x_project_id
            and _is_project_write_tool(tool, tenant_id, tool_source)):
        if selected_binding is not None:
            import project_checkout_custody
            import solar_project_context
            from routers import project_drawings
            try:
                approved = project_checkout_custody.resolve_for_turn(
                    tenant_id, session_id, turn_id, tool=req.tool, params=req.params,
                    catalog_pins={key: getattr(req, key) for key in (
                        "catalog_digest", "catalog_commit", "effective_catalog_digest",
                        "tool_manifest_sha256")}, input_binding=selected_binding)
            except project_checkout_custody.CustodyError:
                approved = None
            if isinstance(approved, project_checkout_custody.DelegatedCheckout):
                if isinstance(idempotency_key, str) and idempotency_key != approved.idempotency_key:
                    return error_response(ErrorCode.BAD_PARAMS, "checkout custody idempotency conflict",
                                          retryable=False, status_code=409)
                return _run_project_write(tool, tenant_id, (x_org_id, x_project_id), req, params,
                    idempotency_key=approved.idempotency_key, capability=approved,
                    tool_source=tool_source)
            token = None
            try:
                token, custody_key = project_checkout_custody.acquire_studio_direct_turn_checkout(
                    tenant_id, session_id, turn_id, input_binding=selected_binding,
                    tool=tool["name"], params=params)
                return _run_project_write(tool, tenant_id, (x_org_id, x_project_id), req, params,
                    idempotency_key=custody_key, capability=token, tool_source=tool_source)
            except project_checkout_custody.CustodyError as exc:
                return JSONResponse(status_code=exc.status_code, content=with_envelope_fields({
                    "error": error_obj(ErrorCode.FORBIDDEN, exc.code, retryable=False),
                    "reason_code": exc.code,
                }))
            except solar_project_context.ProjectContextError as exc:
                return project_drawings._dispatch(lambda: (_ for _ in ()).throw(exc))
            finally:
                if token is not None:
                    project_checkout_custody.release_studio_direct_turn_checkout(tenant_id, selected_binding, token)
        # The tool's legacy "demo" default never names a project drawing.
        if "drawing_id" not in (req.params or {}):
            params.pop("drawing_id", None)
        return _run_project_write(tool, tenant_id, (x_org_id, x_project_id), req, params,
                                  idempotency_key=idempotency_key,
                                  capability=x_checkout_capability,
                                  tool_source=tool_source)

    # An authored tool that declares the W1 graph intake is pinned and anonymous
    # exactly like the trusted read kind; only the broker's execution differs.
    graph_intake = solar_authored_graph.reads_graph(tool)
    if ((capability_catalog.is_local_graph_read(tool) or graph_intake) and "drawing_id" in params
            and (not isinstance(params["drawing_id"], str) or params["drawing_id"] != req.dwg)):
        return JSONResponse(status_code=409, content=with_envelope_fields({
            "error": error_obj(ErrorCode.BAD_PARAMS, "DRAWING_ID_CONFLICT", retryable=False),
            "reason_code": "DRAWING_ID_CONFLICT",
        }))

    availability_version = req.dwg_version if req.dwg_version is not None else "head"
    if (capability_catalog.is_local_graph_read(tool) or graph_intake) and req.dwg_version is None:
        try:
            backend = write_loop.backend_for_tenant(str(tenant_id), aps_live=False, da=None)
            availability_version = _store().load_manifest(
                backend, str(tenant_id), params.get("drawing_id") or req.dwg)["head"]
            if type(availability_version) is not int or availability_version < 1:
                raise ValueError()
        except (KeyError, AttributeError, TypeError, ValueError, OSError, RecursionError, RuntimeError):
            return JSONResponse(status_code=409, content=with_envelope_fields({
                "error": error_obj(ErrorCode.BAD_PARAMS, "GRAPH_CONTEXT_UNAVAILABLE", retryable=False),
                "reason_code": "GRAPH_CONTEXT_UNAVAILABLE",
            }))

    from product_capability_availability import NO_SEED_REQUEST
    availability = entitlements.w1_tool_availability(
        tool, tenant_id, params.get("drawing_id") or req.dwg,
        project_id=x_project_id, version=availability_version,
        seed_request=(params["initialize"] if "initialize" in params and not requires_candidate(tool)
                      else NO_SEED_REQUEST))
    proposal_candidate = None
    if (requires_candidate(tool) and availability is not None
            and availability["refusal_reasons"] == ["proposal_job_required"]):
        try:
            backend = write_loop.backend_for_tenant(str(tenant_id), aps_live=False, da=None)
            proposal_version = (req.dwg_version if req.dwg_version is not None else
                                _store().load_manifest(backend, str(tenant_id), req.dwg)["head"])
            proposal_candidate = resolve_proposal(
                str(tenant_id), req.dwg, proposal_version, req.proposal_job_id, params)
            proposal_state = {"input_reason": None}
        except GraphValidationError as exc:
            proposal_state = {"input_reason": exc.code.lower()}
        availability = entitlements.w1_tool_availability(
            tool, tenant_id, params.get("drawing_id") or req.dwg,
            project_id=x_project_id, version=availability_version,
            seed_request=NO_SEED_REQUEST,
            proposal_state=proposal_state)
    if availability is not None and not availability["runnable"]:
        return JSONResponse(status_code=409, content=with_envelope_fields({
            "error": error_obj(ErrorCode.BAD_PARAMS,
                               "; ".join(availability["refusal_reasons"]),
                               retryable=False),
            "availability": availability,
            "reason_code": availability["refusal_reasons"][0],
        }))

    from product_capability_availability import is_cloud_proposal, is_local_graph_commit, is_local_graph_read
    if is_cloud_proposal(tool):
        from leaf_cloud_client import validate_params as validate_cloud_params
        from leaf_cloud_grants import CloudError

        if not deps.auth_live() or not getattr(tenant_id, "subject", None):
            return error_response(ErrorCode.UNAUTHENTICATED, "cloud_auth_missing",
                                  retryable=False, status_code=401)
        try:
            validate_cloud_params(params)
        except CloudError as exc:
            return error_response(ErrorCode.BAD_PARAMS, exc.classification,
                                  retryable=False, status_code=400)

    if is_local_graph_commit(tool) or is_local_graph_read(tool) or graph_intake:
        if "drawing_id" not in params:
            params["drawing_id"] = req.dwg
        elif not isinstance(params["drawing_id"], str) or params["drawing_id"] != req.dwg:
            return JSONResponse(status_code=409, content=with_envelope_fields({
                "error": error_obj(ErrorCode.BAD_PARAMS, "DRAWING_ID_CONFLICT", retryable=False),
                "reason_code": "DRAWING_ID_CONFLICT",
            }))

    # Exchange the capability for the lock's OWN (holder, fence) before anything
    # is submitted, so the identity that reaches the store was read from the
    # manifest rather than chosen by the caller.
    # write_loop resolves the target from `params.drawing_id`, NOT from `dwg`
    # (which names the intake source). Asking it means the capability is verified
    # against the drawing that will actually be published to.
    target_drawing_id = write_loop.target_drawing_id(params)
    if is_local_graph_read(tool) or graph_intake:
        checkout_holder, checkout_fence = _store().ANONYMOUS_HOLDER, None
    else:
        checkout_holder, checkout_fence = _checkout_identity(
            tenant_id, target_drawing_id, x_checkout_capability)

    dwg_version = req.dwg_version
    if req.solve_context is not None:
        from solar_graph_context import resolve_graph_context

        try:
            if not req.dwg:
                raise GraphValidationError("DRAWING_CONTEXT_REQUIRED")
            backend = write_loop.backend_for_tenant(str(tenant_id), aps_live=False, da=None)
            context = resolve_graph_context(
                backend, str(tenant_id), req.dwg,
                dwg_version if dwg_version is not None else "head")
            dwg_version = context["resolved_version"]
        except GraphValidationError as exc:
            reason = ("persisted_graph_unavailable" if exc.code == "GRAPH_NOT_EMBEDDED"
                      else exc.code.lower())
            return JSONResponse(status_code=409, content=with_envelope_fields({
                "error": error_obj(ErrorCode.BAD_PARAMS, reason, retryable=False),
                "reason_code": reason,
            }))
    if is_local_graph_commit(tool):
        store = _store()
        if checkout_holder == store.ANONYMOUS_HOLDER or checkout_fence is None:
            return JSONResponse(status_code=403, content=with_envelope_fields({
                "error": error_obj(ErrorCode.FORBIDDEN, "CHECKOUT_REQUIRED", retryable=False),
                "reason_code": "CHECKOUT_REQUIRED",
            }))
        if dwg_version is None:
            try:
                backend = write_loop.backend_for_tenant(str(tenant_id), aps_live=False, da=None)
                dwg_version = store.load_manifest(backend, str(tenant_id), target_drawing_id)["head"]
                if type(dwg_version) is not int or dwg_version < 1:
                    raise ValueError()
            except (KeyError, AttributeError, TypeError, ValueError, OSError, RecursionError, RuntimeError):
                return JSONResponse(status_code=409, content=with_envelope_fields({
                    "error": error_obj(ErrorCode.BAD_PARAMS, "GRAPH_CONTEXT_UNAVAILABLE", retryable=False),
                    "reason_code": "GRAPH_CONTEXT_UNAVAILABLE",
                }))

    if is_local_graph_read(tool) or graph_intake:
        dwg_version = availability_version

    aps_live_authorized = False
    # A run lease taken below is released here unless a job now owns it.
    assistant_lease = None
    job_id = None
    try:
        platform_context = jobs.platform_link.resolve_submission_context(
            x_org_id, x_project_id, authorization,
            **({"tenant_context": tenant_id} if is_demo_context(tenant_id) else {}))
        resolved_org = (str(platform_context["org_id"]) if platform_context else None)
        resolved_project = (str(platform_context["project_id"]) if platform_context else None)
        authority_mode = (str(platform_context["authority_mode"])
                          if platform_context else "legacy_sqlite")
        if platform_context is not None:
            if not tool.get("canonical_only"):
                raise ValueError(
                    "project-scoped canonical execution is enabled only for a connected solver adapter")
            if req.dwg_version is not None:
                # Fail closed on ambiguity: canonical drawings pin by version
                # UUID in ``dwg``; the legacy integer pin has no meaning here.
                raise ValueError(
                    "dwg_version applies to the legacy path; canonical runs pin by version UUID in dwg")
            if req.expected_drawing_head is not None:
                raise ValueError(
                    "expected_drawing_head applies only to legacy versioned drawings")
            try:
                input_version_id = str(uuid.UUID(req.dwg))
            except (ValueError, AttributeError):
                raise ValueError("a canonical drawing version UUID is required") from None
            request_tenant = _canonical_tenant_id(tenant_id, platform_context)
            if tool["name"] == "arlo-design":
                try:
                    jobs.platform_link.require_project_access(
                        tenant_id, platform_context["project_id"], write=True)
                except jobs.platform_link.ProjectSessionForbidden:
                    return error_response(ErrorCode.FORBIDDEN, "project access denied",
                                          retryable=False, status_code=403)
                except LookupError:
                    return error_response(ErrorCode.BAD_PARAMS, "project not found",
                                          retryable=False, status_code=404)
            job_id = jobs.platform_link.submit_canonical_solve(
                platform_context, request_tenant, str(tool["name"]), params,
                idempotency_key, input_version_id)
        else:
            if tool.get("canonical_only"):
                raise ValueError("X-Org-Id and X-Project-Id are required for this canonical solver")
            exact_pins_required = required == "run_write" and (
                os.environ.get("LEAF_EXACT_WRITE_PINS_REQUIRED", "0") == "1"
                or (
                    deps.auth_live()
                    and isinstance(tenant_id, deps.TenantContext)
                    and getattr(tenant_id, "backedge", False)
                )
            )
            exact_pin_values = (
                req.expected_drawing_head,
                req.dwg_version,
                req.catalog_commit,
                req.effective_catalog_digest,
                req.tool_manifest_sha256,
            )
            if exact_pins_required and any(value is None for value in exact_pin_values):
                raise ValueError(
                    "conversational write requires exact catalog and drawing pins")
            if req.expected_drawing_head is not None:
                if req.dwg_version != req.expected_drawing_head:
                    raise ValueError(
                        "approved drawing version does not match expected drawing head")
                if not all((req.catalog_commit, req.effective_catalog_digest,
                            req.tool_manifest_sha256)):
                    raise ValueError(
                        "write approval is missing exact catalog generation pins")
                if not text_matches(req.tool_manifest_sha256, current_catalog_digest):
                    raise ValueError(
                        "tool manifest changed after approval; refresh tools and confirm again")
                current_pin = (
                    customization_service.effective_catalog_pin(str(tenant_id))
                    or deps.base_catalog_pin(deps.all_tools(str(tenant_id)))
                )
                if not (
                    text_matches(req.catalog_commit, current_pin["catalog_commit"])
                    and text_matches(
                        req.effective_catalog_digest,
                        current_pin["effective_catalog_digest"],
                    )
                ):
                    raise ValueError(
                        "effective catalog changed after approval; refresh tools and confirm again")
                if is_local_graph_commit(tool) or is_local_graph_read(tool) or graph_intake:
                    try:
                        backend = write_loop.backend_for_tenant(str(tenant_id), aps_live=False, da=None)
                        current_head = _store().load_manifest(backend, str(tenant_id), target_drawing_id)["head"]
                        if type(current_head) is not int or current_head < 1:
                            raise TypeError()
                    except (KeyError, AttributeError, TypeError, ValueError, OSError, RecursionError, RuntimeError):
                        return JSONResponse(status_code=409, content=with_envelope_fields({
                            "error": error_obj(ErrorCode.BAD_PARAMS, "GRAPH_CONTEXT_UNAVAILABLE", retryable=False),
                            "reason_code": "GRAPH_CONTEXT_UNAVAILABLE",
                        }))
                else:
                    current_head = _legacy_drawing_head(str(tenant_id), req.dwg)
                if current_head != req.expected_drawing_head:
                    raise ValueError(
                        "drawing head changed after approval; refresh drawing state and confirm again")
            if required == "run_write":
                store = _store()
                if store.authority_mode() == "postgres":
                    # Refuse before the durable job insert. The worker repeats
                    # this check immediately before paid APS work, closing the
                    # race between this preflight and execution. Legacy keeps
                    # its first-write bootstrap and unlocked-write contract.
                    backend = write_loop.backend_for_tenant(
                        str(tenant_id), aps_live=False, da=None)
                    if (_assistant_run_lease_eligible(
                            tenant_id, session_id, turn_id, idempotency_key)
                            and checkout_fence is None
                            and checkout_holder == store.ANONYMOUS_HOLDER):
                        lease = _take_assistant_run_lease(
                            store, backend, tenant_id, target_drawing_id)
                        if isinstance(lease, JSONResponse):
                            return lease
                        assistant_lease = (store, backend, target_drawing_id) + lease
                        checkout_holder, checkout_fence = lease
                    try:
                        store.authorize_checkout(
                            backend, str(tenant_id), target_drawing_id,
                            checkout_holder, checkout_fence)
                    except store.CheckoutDenied as exc:
                        return error_response(
                            ErrorCode.FORBIDDEN, str(exc), retryable=False,
                            status_code=403)
            trusted_live_catalog_digests = {
                deps.catalog_tool_digest(row)
                for row in deps.load_engine_registry_tools()
                if row.get("aps_live") is True
            }
            aps_live_authorized = catalog.live_aps_runtime_authorized(
                tool_view,
                aps_live_enabled=deps.APS_LIVE,
                trusted_live_catalog_digests=trusted_live_catalog_digests,
                tool_source=tool_source,
                operator_owned_engine_source=(
                    deps.TOOL_SOURCE_OPERATOR_OWNED_ENGINE
                ),
            )
            if is_local_graph_commit(tool) or is_local_graph_read(tool) or graph_intake:
                aps_live_authorized = False
            from integration_helpers import integration_slugs, CapabilityError
            try:
                integrated = integration_slugs(tool.get("capabilities", []))
            except CapabilityError:
                return JSONResponse({"detail": "invalid_capability"}, 422)
            owner = {}
            if integrated:
                if not _integration_member(tenant_id):
                    return JSONResponse({"detail": "forbidden"}, 403)
                owner["integration_owner"] = dict(subject_id=tenant_id.subject, tier=tenant_id.tier)
            job_id = jobs.submit_job(
                tenant_id, tool, params, req.dwg,
                aps_live=aps_live_authorized, **owner,
                org_id=resolved_org, project_id=resolved_project,
                dwg_version=dwg_version,
                idempotency_key=idempotency_key, authority_mode=authority_mode,
                platform_context=platform_context,
                # Derived from the VERIFIED capability, never from the request
                # body. A caller that proved nothing gets the RESERVED anonymous
                # id, which no lock can ever hold (store.acquire_checkout refuses
                # it), so its run is refused against every active lock and still
                # publishes freely on an unlocked drawing.
                # A local graph commit is the exception: it requires a held checkout.
                checkout_holder=checkout_holder,
                checkout_fence=checkout_fence,
                entity_scope=binding,
                **({"solve_context": req.solve_context.model_dump()}
                   if req.solve_context is not None else {}),
                **({"proposal_candidate": proposal_candidate}
                   if proposal_candidate is not None else {}),
            )
    except DemoActorRefused:
        return _demo_refusal()
    except DemoActorUnavailable:
        return error_response(ErrorCode.INTERNAL, "job store unavailable",
                              retryable=True, status_code=503)
    except GraphValidationError as exc:
        return JSONResponse(status_code=409, content=with_envelope_fields({
            "error": error_obj(ErrorCode.BAD_PARAMS, exc.code, retryable=False),
            "reason_code": exc.code.lower(),
        }))
    except jobs.TenantInflightCapExceeded as exc:
        response = error_response(
            ErrorCode.QUOTA_EXCEEDED, str(exc), retryable=True, status_code=429)
        return JSONResponse(status_code=429, content={
            **json.loads(response.body),
            "quota_kind": "tenant_inflight", "limit": exc.limit, "used": exc.in_flight,
        })
    except jobs.platform_link.CanonicalEntitlementDenied as exc:
        # STORED-org entitlement denial from the canonical choke point (P1
        # floor): hand the documented 403/503 envelope back verbatim — never
        # rewrap it as BAD_PARAMS.
        return exc.response
    except ValueError as exc:
        message = str(exc)
        return error_response(
            ErrorCode.BAD_PARAMS, message, retryable=False,
            status_code=400 if "required" in message else 409,
        )
    finally:
        if assistant_lease is not None and job_id is None:
            _release_assistant_run_lease(tenant_id, assistant_lease)

    if wait:
        if platform_context is None:
            rec = jobs.wait_for_terminal(job_id, timeout_s=jobs.job_max_s() + 30)
        else:
            deadline = time.time() + jobs.job_max_s() + 30
            if is_demo_context(tenant_id):
                rec, denied = _demo_observation(job_id, tenant_id)
                if denied is not None:
                    return denied
            else:
                rec = _job_for_tenant(job_id, str(tenant_id))
            while rec is not None and rec["status"] not in (*jobs.TERMINAL, "approval_required") \
                    and time.time() < deadline:
                time.sleep(0.1)
                if is_demo_context(tenant_id):
                    rec, denied = _demo_observation(job_id, tenant_id)
                    if denied is not None:
                        return denied
                else:
                    rec = _job_for_tenant(job_id, str(tenant_id))
        if rec is None:
            return error_response(ErrorCode.INTERNAL, "job record vanished", retryable=False)
        if rec["status"] == "approval_required":
            return JSONResponse(_pending_body(rec, tenant_id, _record_body(rec)), 202,
                                headers={"Cache-Control": "no-store"})
        if rec["status"] == "complete":
            rec = _with_client_delivery(rec)
            return JSONResponse(status_code=200, content=rec["result"])
        env = jobs.failed_envelope_from(rec)
        code = env["error"]["error_code"]
        status = DEFAULT_HTTP_STATUS.get(code, 500)
        if (rec.get("error") or {}).get("reason_code") == "LAYER_NOT_FOUND":
            status = 404
            env["error"].update(reason_code="LAYER_NOT_FOUND",
                next_action="Choose a layer from the drawing's layer list.")
        return JSONResponse(status_code=status, content=env)

    body = deps.tenant_echo(
        with_envelope_fields({"job_id": job_id, "status": "submitted"}), tenant_id
    )
    # Measured HERE, on the 202 path ONLY. `?wait=1` above blocks on execution and
    # returns 200, so timing it would put engine seconds into a submit metric and
    # recreate exactly the coupling test_1b exists to forbid. Two request
    # populations with two different contracts do not share one gauge.
    _emit_submit_latency(
        (time.perf_counter() - submit_t0) * 1000.0,
        aps_live_authorized, str(tenant_id), tool.get("name") or req.tool, job_id,
    )
    return JSONResponse(status_code=202, content=body)


def _running_split_progress(rec, tenant_id):
    context = rec.get("execution_context")
    adapter = capability_catalog.capability_adapter(rec.get("tool_name"))
    if (rec.get("status") != "running" or adapter != capability_catalog.CLOUD_PROPOSAL_ADAPTER
            or not isinstance(context, dict)
            or context.get("schema") != "leaf.solar-project-graph-job.v1"):
        return None
    try:
        db = jobs.platform_link.platform_db()
        from leaf_platform import project_solve_store
        scope = project_solve_store.ExchangeScope(
            uuid.UUID(str(rec["org_id"])), uuid.UUID(str(rec["project_id"])),
            uuid.UUID(str(context["drawing_id"])), uuid.UUID(str(rec["job_id"])))
        binding = context["solve_binding"]
        input_version = uuid.UUID(str(rec["input_version_id"]))
        return db.run_transaction(lambda conn: project_solve_store.read_running_split_progress(
            scope, tenant_id=tenant_id, input_version_id=input_version,
            graph_revision=binding["expected_rev"], graph_sha256=binding["graph_sha256"],
            conn=conn, source_sha=os.environ.get("LEAF_SOURCE_SHA")), read_only=True, max_attempts=1)
    except Exception:
        # Optional progress must not turn a readable job status into an error.
        return None


def _readable_job(job_id, tenant, tenant_id, *, verify_project_read=False):
    if is_demo_context(tenant):
        rec, denied = _demo_observation(job_id, tenant)
        if denied is not None:
            return None, denied
    else:
        rec = _job_for_tenant(job_id, tenant_id)
    # 404 (never 403) both when the job is unknown AND when it belongs to another
    # tenant — no cross-tenant existence leak (security-audit F8).
    if rec is None or rec.get("tenant_id") != tenant_id:
        return None, error_response(ErrorCode.BAD_PARAMS, f"unknown job_id: {job_id}",
                              retryable=False, status_code=404)
    return rec, _access_error(rec, tenant, job_id, verify_project_read=verify_project_read)


def _integration_member(tenant):
    return (deps.auth_live() and isinstance(tenant, deps.TenantContext)
            and tenant.authority_resolved and not tenant.verified_demo and not tenant.backedge
            and tenant.subject and tenant.tier != "guest" and tenant.org_id == str(tenant))


def _approval_access(rec, tenant, *, write=False):
    import integration_jobs
    if not _integration_member(tenant):
        raise ValueError
    exe = integration_jobs.owned(rec, str(tenant), tenant.subject)
    if rec.get("project_id"):
        org = jobs.platform_link.require_project_access(
            tenant, uuid.UUID(str(rec["project_id"])), write=write)
        if str(org) != str(tenant):
            raise ValueError
    return exe["integration"]["pending"]


def _pending_body(rec, tenant, body):
    if rec.get("status") == "approval_required":
        try:
            body["pending_approval"] = _approval_access(rec, tenant)
        except Exception:
            body.pop("pending_approval", None)
    return body


def _resume(job_id, tenant):
    import integration_jobs
    try:
        rec = jobs.get_job(job_id)
        if rec is None or rec["tenant_id"] != str(tenant) or not _integration_member(tenant):
            return JSONResponse({"detail": "forbidden"}, 403)
        if rec["status"] != "approval_required":
            return JSONResponse({"detail": "not_paused"}, 409)
        _approval_access(rec, tenant, write=True)
        if _access_error(rec, tenant, job_id, write=True) is not None:
            raise ValueError
    except Exception:
        return JSONResponse({"detail": "forbidden"}, 403)
    if not integration_jobs.resume(rec, str(tenant), tenant.subject):
        return JSONResponse({"detail": "approval_unavailable"}, 409)
    return JSONResponse({"job_id": job_id, "status": "submitted"}, 202)


@router.post("/api/jobs/{job_id}/resume")
async def resume_job(job_id: str, request: Request, tenant=Depends(deps.require_tenant)):
    async def empty_body():
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 64:
                return False
            body.extend(chunk)
        return json.loads(body.decode()) == {}

    try:
        if len(job_id) > 128 or not await asyncio.wait_for(empty_body(), timeout=3):
            raise ValueError
    except Exception:
        return JSONResponse({"detail": "invalid_request"}, 422)
    return await asyncio.to_thread(_resume, job_id, tenant)


@router.get("/api/jobs/{job_id}")
def get_job(job_id: str, tenant=Depends(deps.require_tenant), *,
            assembly_input_version: Optional[uuid.UUID] = None,
            include_solve_progress: bool = False):
    tenant_id = _bound_tenant_id(tenant)
    rec, denied = _readable_job(job_id, tenant, tenant_id)
    if denied is not None:
        return denied
    if assembly_input_version is not None:
        from solar_project_solve import readonly_assembly_attribution
        return with_envelope_fields({"ok": True, "assembly_attribution":
            readonly_assembly_attribution(tenant, rec, assembly_input_version)})
    body = _pending_body(rec, tenant, _record_body(_with_client_delivery(rec)))
    if include_solve_progress:
        progress = _running_split_progress(rec, tenant_id)
        if progress is not None:
            body["solve_progress"] = progress
    return body


def _saved_job_sample_pins(record):
    if record["status"] != "complete":
        return {}
    context = record.get("execution_context")
    if isinstance(context, dict) and context.get("schema") == "leaf.project-read-job.v1":
        return {"tool_manifest_sha256": context.get("catalog_digest"),
                "drawing_id": context.get("drawing_id"),
                "drawing_version": context.get("input_version_id")}
    version = record.get("dwg_version")
    return {"tool_manifest_sha256": jobs.stored_tool_manifest_digest(record),
            "drawing_id": record.get("dwg"),
            "drawing_version": str(version) if version is not None else None}


@router.get("/api/jobs/{job_id}/compare")
def compare_jobs(
    job_id: str, other_job_id: str, sample_drawing_id: str, sample_drawing_version: str,
    sample_tool_manifest_sha256: str = Query(pattern=r"^sha256:[0-9a-f]{64}$"),
    tenant=Depends(deps.require_tenant),
):
    """Compare two saved runs with the caller's sample identity."""
    if job_id == other_job_id:
        return error_response(ErrorCode.BAD_PARAMS, "comparison requires two distinct job IDs",
                              retryable=False, status_code=400)
    tenant_id = _bound_tenant_id(tenant)
    records = []
    for candidate in (job_id, other_job_id):
        record, denied = _readable_job(candidate, tenant, tenant_id, verify_project_read=True)
        if denied is not None:
            return denied
        records.append(record)

    expected = {"tool_manifest_sha256": sample_tool_manifest_sha256,
                "drawing_id": sample_drawing_id, "drawing_version": sample_drawing_version}
    comparisons = []
    for record in records:
        pins = _saved_job_sample_pins(record)
        unavailable = [field for field in expected if not pins.get(field)]
        mismatches = [field for field, value in expected.items()
                      if field not in unavailable and pins[field] != value]
        matches = False if mismatches else (None if unavailable else True)
        comparisons.append({"job_id": record["job_id"], "status": record["status"],
                            "tool_manifest_sha256": pins.get("tool_manifest_sha256"),
                            "matches_sample": matches, "mismatched_fields": mismatches,
                            "unavailable_fields": unavailable})
    return with_envelope_fields({"ok": True, "jobs": comparisons,
        "matching_job_ids": [row["job_id"] for row in comparisons if row["matches_sample"] is True]})


@router.post("/internal/jobs/{job_id}/callback")
def terminal_callback(job_id: str, callback: TerminalCallback,
                      x_tenant_id: Optional[str] = Header(default=None),
                      x_broker_secret: Optional[str] = Header(default=None)):
    """Idempotent worker callback, fail-closed behind the broker credential.

    The public tenant session is deliberately insufficient authority to complete
    work. The configured broker secret, tenant correlation, and active lease owner
    must all match. A repeated matching callback returns success; a differing
    terminal result is retained as a conflict and cannot overwrite the first.
    """
    secret = os.environ.get("LEAF_BROKER_SECRET")
    if not secret:
        return error_response(ErrorCode.INTERNAL, "worker callbacks are disabled",
                              retryable=False, status_code=503)
    if not text_matches(x_broker_secret, secret):
        return error_response(ErrorCode.BAD_PARAMS, "invalid worker callback credential",
                              retryable=False, status_code=401)
    rec = jobs.get_job(job_id)
    if rec is None or rec.get("tenant_id") != str(x_tenant_id):
        return error_response(ErrorCode.BAD_PARAMS, f"unknown job_id: {job_id}",
                              retryable=False, status_code=404)
    try:
        outcome = jobs.complete_callback(job_id, callback.status, result_env=callback.result,
                                         error=callback.error, provenance=callback.provenance,
                                         worker_id=callback.worker_id)
    except ValueError as exc:
        return error_response(ErrorCode.BAD_PARAMS, str(exc), retryable=False, status_code=400)
    if outcome == "conflict":
        return error_response(ErrorCode.BAD_PARAMS, "conflicting terminal callback",
                              retryable=False, status_code=409)
    if outcome == "not_owner":
        return error_response(ErrorCode.BAD_PARAMS, "callback lease is not current",
                              retryable=True, status_code=409)
    return _record_body(jobs.get_job(job_id) or rec)


def _terminal_count_assertion(rec: Dict[str, Any], expected_count: int) -> Dict[str, Any]:
    assertion = {"rule": "count", "expected": expected_count}
    if rec["status"] != "complete":
        return {**assertion, "verdict": "UNREADABLE", "reason": "job_failed"}

    envelope = rec.get("result")
    count_type = _result_count_type(envelope)
    if count_type == "missing":
        return {**assertion, "verdict": "UNREADABLE", "reason": "count_missing"}
    if count_type != "integer" or envelope["result"]["count"] < 0:
        return {**assertion, "verdict": "UNREADABLE", "reason": "count_invalid"}
    observed = envelope["result"]["count"]
    return {**assertion, "observed": observed, "verdict": "PASS" if observed == expected_count else "FAIL"}


@router.get("/api/jobs/{job_id}/stream")
async def stream_job(
    job_id: str,
    tenant=Depends(deps.require_tenant),
    *,
    expected_count: Annotated[int | None, Query(ge=0)] = None,
):
    """SSE: emit each (status, progress) transition; close after terminal.

    Async generator (B1): a sync generator here is consumed via AnyIO's
    threadpool, pinning one of its ~40 worker threads for the stream's whole
    lifetime — N concurrent streams starve every sync endpoint. The 0.5s cadence
    now awaits on the event loop; the per-tick DB read hops to a thread so the
    loop never blocks on the jobs-module lock. If expected_count is supplied,
    the terminal frame carries the assertion evaluated against the saved result."""
    tenant_id = _bound_tenant_id(tenant)
    if is_demo_context(tenant):
        _rec0, denied = await asyncio.to_thread(_demo_observation, job_id, tenant)
        if denied is not None:
            return denied
    else:
        _rec0 = await asyncio.to_thread(_job_for_tenant, job_id, tenant_id)
    if _rec0 is None or _rec0.get("tenant_id") != tenant_id:
        return error_response(ErrorCode.BAD_PARAMS, f"unknown job_id: {job_id}",
                              retryable=False, status_code=404)
    verify_project_read = expected_count is not None
    denied = await asyncio.to_thread(
        _access_error, _rec0, tenant, job_id, verify_project_read=verify_project_read,
    )
    if denied is not None:
        return denied

    async def event_stream():
        last = None
        deadline = time.time() + jobs.job_max_s() + 60
        while time.time() < deadline:
            if is_demo_context(tenant):
                rec, denied = await asyncio.to_thread(_demo_observation, job_id, tenant)
            else:
                rec = await asyncio.to_thread(_job_for_tenant, job_id, tenant_id)
                denied = await asyncio.to_thread(
                    _access_error, rec, tenant, job_id, verify_project_read=verify_project_read,
                )
            if rec is None or denied is not None:
                payload = (json.loads(denied.body) if denied is not None and is_demo_context(tenant)
                           else {"job_id": job_id, "status": "unknown"})
                yield "data: " + json.dumps(payload) + "\n\n"
                return
            key = (rec["status"], rec["progress"])
            terminal = rec["status"] in jobs.TERMINAL
            if key != last:
                last = key
                payload = {
                    "job_id": job_id,
                    "status": rec["status"],
                    "progress": rec["progress"],
                    "elapsed_ms": rec["elapsed_ms"],
                    "error": rec["error"],
                }
                if rec["status"] == "approval_required":
                    await asyncio.to_thread(_pending_body, rec, tenant, payload)
                    terminal = True
                if terminal and rec["status"] in jobs.TERMINAL and expected_count is not None:
                    payload["deciding_assertion"] = _terminal_count_assertion(rec, expected_count)
                yield "data: " + json.dumps(payload) + "\n\n"
            if terminal:
                return
            await asyncio.sleep(0.5)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


_LIST_TRIMMED_RESULT_KEYS = ("solver_result", "solver_input")


def _trim_list_body(body):
    """List-only projection: drop solver bodies; GET /api/jobs/{id} keeps them. Never mutates its input."""
    if not isinstance(body, dict):
        return body
    result = body.get("result")
    if not isinstance(result, dict) or not any(key in result for key in _LIST_TRIMMED_RESULT_KEYS):
        return body
    return {
        **body,
        "result": {key: value for key, value in result.items() if key not in _LIST_TRIMMED_RESULT_KEYS},
        "result_trimmed": True,
    }


_COUNT_TYPES = {
    bool: "boolean",
    int: "integer",
    float: "number",
    str: "string",
    type(None): "null",
    list: "array",
    dict: "object",
}


def _result_count_type(envelope: Any) -> str:
    result = envelope.get("result") if isinstance(envelope, dict) else None
    if not isinstance(result, dict) or "count" not in result:
        return "missing"
    return _COUNT_TYPES.get(type(result["count"]), "unknown")


@router.get("/api/jobs")
def list_jobs(
    limit: int = 20, tenant=Depends(deps.require_tenant), summary: bool = False,
    include_count_type: bool = False,
):
    """List visible jobs with optional count types for completed results."""
    if investor_demo.is_investor_context(tenant):
        return with_envelope_fields({"jobs": []})
    # Scope strictly to the RESOLVED caller tenant; a client-supplied tenant_id is
    # never trusted (security-audit F1 — this endpoint had no auth + unbound scope).
    actor = None
    if is_demo_context(tenant):
        try:
            actor = resolve_demo_actor(tenant)
        except DemoActorRefused:
            return _demo_refusal()
        except Exception:
            return error_response(ErrorCode.INTERNAL, "job store unavailable",
                                  retryable=True, status_code=503)
    try:
        access_options = {}
        if actor is not None:
            bound_tenant_id = actor.server_tenant
            canonical = jobs.platform_link.list_canonical_jobs(actor.server_tenant, limit=limit, strict=True)
            legacy = jobs.list_jobs(actor.server_tenant, limit)
        else:
            if deps.auth_live() and isinstance(tenant, deps.TenantContext) and tenant.subject:
                # Fresh once for THIS response, including project membership checks.
                # A context marker or a prior request's binding is not authority.
                binding = jobs.platform_link.resolve_caller_binding(tenant)
                bound_tenant_id = str(binding.platform_tenant_id) if binding is not None else str(tenant)
                if binding is not None:
                    access_options = {"binding": binding, "bound_tenant_id": bound_tenant_id}
            else:
                bound_tenant_id = _bound_tenant_id(tenant)
            canonical = jobs.platform_link.list_canonical_jobs(bound_tenant_id, limit=limit)
            legacy = jobs.list_jobs(bound_tenant_id, limit)
        visible = []
        seen = set()
        for rec in canonical + legacy:
            if jobs.job_store_mode() == "postgres" and rec in canonical:
                rec = jobs._pg_store.linked_capability_job(
                    str(rec["job_id"]), bound_tenant_id) or rec
            if actor is not None:
                # The entry lookup already validated this actor's live membership.
                if (rec.get("tenant_id") != actor.server_tenant
                        or str(rec.get("org_id")) != str(actor.org_id)
                        or str(rec.get("project_id")) != str(actor.project_id)
                        or rec["job_id"] in seen):
                    continue
            elif (rec.get("tenant_id") != bound_tenant_id
                    or _access_error(rec, tenant, rec["job_id"], **access_options) is not None
                    or rec["job_id"] in seen):
                continue
            visible.append(rec)
            seen.add(rec["job_id"])
        rows = []
        for rec in visible[:limit]:
            row = _summary_body(rec) if summary else _trim_list_body(_record_body(rec))
            if include_count_type and rec["status"] == "complete":
                row["count_type"] = _result_count_type(rec.get("result"))
            rows.append(_pending_body(rec, tenant, row))
        return with_envelope_fields({"jobs": rows})
    except Exception:
        if actor is None:
            raise
        return error_response(ErrorCode.INTERNAL, "job store unavailable",
                              retryable=True, status_code=503)


@router.get("/api/platform/capabilities")
def platform_capabilities(
    tenant=Depends(deps.require_tenant),
    x_org_id: Optional[str] = Header(default=None),
    x_project_id: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    """Authenticated capability truth; never promotes from configuration alone."""
    try:
        context = jobs.platform_link.resolve_submission_context(
            x_org_id, x_project_id, authorization,
            **({"tenant_context": tenant} if is_demo_context(tenant) else {}))
    except DemoActorRefused:
        return _demo_refusal()
    except DemoActorUnavailable:
        return error_response(ErrorCode.INTERNAL, "job store unavailable",
                              retryable=True, status_code=503)
    except ValueError as exc:
        return error_response(ErrorCode.BAD_PARAMS, str(exc), retryable=False, status_code=409)
    if context is None:
        return error_response(ErrorCode.BAD_PARAMS, "X-Project-Id is required",
                              retryable=False, status_code=400)
    try:
        _canonical_tenant_id(tenant, context)
    except DemoActorRefused:
        return _demo_refusal()
    except DemoActorUnavailable:
        return error_response(ErrorCode.INTERNAL, "job store unavailable",
                              retryable=True, status_code=503)
    except ValueError as exc:
        return error_response(ErrorCode.BAD_PARAMS, str(exc), retryable=False, status_code=409)
    health = jobs.platform_link.canonical_worker_health(AUTOFILL_TOOL)
    now = datetime.now(timezone.utc)
    tier = entitlements.resolve_studio_tier(tenant)
    roles, elevated = entitlements.resolve_roles(tenant)
    try:
        policy = entitlements.entitlements_for(tier, roles, elevated)
    except entitlements.EntitlementsError:
        # An unreadable policy grants nothing; the projection reports
        # not-entitled while the write path answers with the structured 503.
        policy = {}
    # THE CATALOG EMITS, NOT THIS ENDPOINT. Until now this route hand-built ONE
    # descriptor inline: its id, label, description, tool capabilities and
    # entitlements were all typed here, and the other six release-gate
    # capabilities had no entry at all, so the console could not even name them.
    # Every id and label now comes from the ratified catalog, which is pinned
    # character-for-character against leaf_website's `capabilityCatalog.ts`, and
    # the six unmeasured capabilities come back fail-closed rather than missing.
    #
    # The measurement below is the ONLY thing this route still owns, which is the
    # split the catalog module was written for: it holds no routing and no health
    # probing, and this route holds no capability vocabulary.
    live = {SOLVE_CAPABILITY: _measured_solve_availability(health, now)}
    descriptors = capability_catalog.build_descriptors(
        live, _entitled_by_capability(policy), now)
    return with_envelope_fields({
        "contractVersion": PLATFORM_CONTRACT_VERSION,
        "projectId": str(context["project_id"]),
        "capabilities": descriptors,
    })


@router.post("/api/jobs/{job_id}/close")
def close_job(job_id: str, tenant_id: str = Depends(deps.require_tenant)):
    """Tab-close / session-end signal: mark this in-flight job's owner gone so the
    orphan reaper fails it (and its APS WorkItem can be reaped broker-side).
    Idempotent. 404s (not 403) on a job owned by another tenant — never leaks
    existence across the tenant boundary. Verified demos use the observation
    boundary's explicit refusal and current project write authorization."""
    if is_demo_context(tenant_id):
        rec, denied = _demo_observation(job_id, tenant_id, write=True, missing_is_404=True)
    else:
        rec = jobs.get_job(job_id)
        if rec is None and jobs.job_store_mode() == "postgres":
            rec = jobs._pg_store.linked_capability_job(job_id, _bound_tenant_id(tenant_id))
        if rec is None or _bound_tenant_id(tenant_id) != rec["tenant_id"]:
            return error_response(ErrorCode.BAD_PARAMS, f"unknown job_id: {job_id}",
                                  retryable=False, status_code=404)
        denied = _access_error(rec, tenant_id, job_id, write=True)
    if denied is not None:
        return denied
    job_id = rec["job_id"]
    try:
        _rec = jobs.get_job(job_id)
        if is_demo_context(tenant_id) and _rec is None:
            linked = None
            if jobs.job_store_mode() == "postgres":
                linked = jobs._pg_store.linked_capability_job(job_id, _bound_tenant_id(tenant_id))
            if linked is None:
                # Canonical-only jobs have no legacy close signal to update.
                return error_response(ErrorCode.BAD_PARAMS, f"unknown job_id: {job_id}",
                                      retryable=False, status_code=404)
        if _rec is not None and _rec.get("tenant_id") != _bound_tenant_id(tenant_id):
            # Another tenant's job — silently no-op (beacon path, keep it 200/idempotent).
            return JSONResponse(status_code=200,
                                content=with_envelope_fields({"job_id": job_id, "closed": False}))
        flagged = jobs.mark_job_closed(job_id)
        after = jobs.get_job(job_id)
    except Exception:
        if not is_demo_context(tenant_id):
            raise
        return error_response(ErrorCode.INTERNAL, "job store unavailable",
                              retryable=True, status_code=503)
    return with_envelope_fields(deps.tenant_echo(
        {"job_id": job_id, "closed": bool(flagged),
         "status": after["status"] if after else "unknown"}, tenant_id))
