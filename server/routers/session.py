"""Drawing intake (contract section 1) and drawing-independent identity proof."""
from __future__ import annotations

import requests
from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

import api_cost_meter
import broker_client
import deps
import drawing_identity
import investor_demo
from envelopes import ErrorCode, error_response, with_envelope_fields

from routers import studio_tickets

router = APIRouter()
router.include_router(studio_tickets.router)


@router.get("/api/session/identity")
def session_identity(tenant=Depends(deps.require_active_tenant)):
    """Prove the active account identity without reading a drawing."""
    body = {"cost_meter_enabled": api_cost_meter.cost_meter_enabled()}
    if studio_tickets.enabled() and studio_tickets.eligible(tenant):
        body["tickets_enabled"] = True
    workspace = deps.workspace_view(tenant)
    if workspace is not None:
        body["workspace"] = workspace
    terms = _terms_status(tenant)
    if terms is not None:
        body["terms"] = terms
    body["ai_budget"] = _ai_budget(tenant)
    return deps.tenant_echo(body, tenant)


def _ai_budget(tenant) -> dict:
    """Studio Lite AI budget ({source, granted_usd, remaining_usd, exhausted});
    never fails the identity. The grant subject is the VERIFIED session
    subject inside studio_paid_turns, never request input."""
    import studio_paid_turns  # noqa: PLC0415 - lazy money-path import

    try:
        return studio_paid_turns.ai_budget(tenant)
    except Exception:  # noqa: BLE001 - ai_budget never raises; belt and braces
        return {"source": "none", "granted_usd": 0.0, "remaining_usd": 0.0,
                "exhausted": False, "unavailable": True}


_TERMS_KEYS = ("current_terms_version", "current_privacy_version", "accepted_terms_version",
               "accepted_privacy_version", "accepted_at")


def _legal():
    import platform_link  # noqa: PLC0415 - collision-safe package alias

    platform_link.platform_db()
    from leaf_platform import studio_legal  # noqa: PLC0415

    return studio_legal


def _terms_binding(subject: str):
    """The caller's active platform binding, resolved exactly as get_write_actor
    resolves actor.binding_id: from the VERIFIED subject, never a client header."""
    import platform_link  # noqa: PLC0415

    return platform_link.platform_store().resolve_active_identity_binding("auth0", subject)


def _terms_connection():
    import platform_link  # noqa: PLC0415

    return platform_link.platform_db().connection()


def _terms_unavailable() -> dict:
    out = dict.fromkeys(_TERMS_KEYS)
    out.update(needs_acceptance=True, unavailable=True)
    return out


def _terms_status(tenant):
    """Terms/Privacy acceptance for a signed-in org identity, else None (omitted).

    Guests, demo, investor, back-edge and auth-off identities carry no terms.
    Fails closed: any config, store or binding failure answers
    needs_acceptance with unavailable, never a 500 and never a logged value."""
    if not deps.auth_live() or not isinstance(tenant, deps.TenantContext):
        return None
    if (getattr(tenant, "verified_demo", False) or getattr(tenant, "backedge", False)
            or getattr(tenant, "verified_trial", False)
            or investor_demo.is_investor_context(tenant)):
        return None
    subject, org_id = tenant.subject, tenant.org_id
    if not isinstance(subject, str) or not subject.strip() or not org_id:
        return None
    import trial_actor  # noqa: PLC0415

    if trial_actor.is_guest_subject(subject):
        return None
    try:
        legal = _legal()
        current_terms, current_privacy = legal.current_versions()
        binding = _terms_binding(subject)
        if binding is None or str(binding.platform_tenant_id) != str(org_id):
            return _terms_unavailable()
        with _terms_connection() as conn:
            latest = legal.latest_acceptance(
                conn, principal_kind="org", principal_id=str(binding.platform_tenant_id),
                actor_binding_id=binding.binding_id)
    except Exception:  # noqa: BLE001 - terms status must never fail the identity
        return _terms_unavailable()
    accepted_terms = latest["terms_version"] if latest else None
    accepted_privacy = latest["privacy_version"] if latest else None
    return {
        "current_terms_version": current_terms,
        "current_privacy_version": current_privacy,
        "accepted_terms_version": accepted_terms,
        "accepted_privacy_version": accepted_privacy,
        "accepted_at": latest["accepted_at"] if latest else None,
        "needs_acceptance": not (accepted_terms == current_terms
                                 and accepted_privacy == current_privacy),
    }


def _stored_drawing_intake(tenant: str, drawing_id: str):
    """Read an existing tenant drawing without crossing the APS boundary.

    Account uploads are already extracted into the credential-free drawing
    store before the browser opens them.  A missing manifest means this is a
    curated library drawing, so the live route may continue to the broker.
    """
    import store  # noqa: PLC0415 - lazy store boundary
    import write_loop  # noqa: PLC0415 - lazy store boundary

    backend = write_loop.upload_backend_for_tenant(str(tenant))
    try:
        store.load_manifest(backend, str(tenant), drawing_id)
    except KeyError:
        return None
    _, intake = write_loop.read_intake(
        backend, str(tenant), drawing_id, "head")
    return intake


@router.get("/api/session")
def session(dwg: str = "rooftop_demo", tenant=Depends(deps.require_active_tenant)):
    """Return the Intake JSON (contract section 1). APS_LIVE=0 -> cached sample.

    AUTH (LEAF_AUTH_LIVE): `require_active_tenant` is a no-op passthrough when off, so
    the body is byte-identical to today. When on, it enforces the Bearer token
    and resolves the current platform identity binding before any drawing read.
    The success body additively echoes that canonical `tenant_id`/`org_id`.

    APS_LIVE=1 extraction crosses the same internal broker boundary as tool
    runs. The app process never calls the APS client or reads its credential.
    """
    identity = drawing_identity.curated_identity(dwg)
    if investor_demo.is_investor_context(tenant):
        if identity is not drawing_identity.CURATED_DEMO:
            return error_response(ErrorCode.BAD_PARAMS, "drawing unavailable",
                                  retryable=False, status_code=404)
        return _cached_intake(tenant)
    store_dwg = drawing_identity.store_id(dwg)
    source_dwg = drawing_identity.source_id(dwg)
    if deps.APS_LIVE:
        import write_loop  # noqa: PLC0415 - lazy, keeps module import surface

        try:
            intake = _stored_drawing_intake(str(tenant), store_dwg)
        except write_loop.ProofStateUnreadable as exc:
            return error_response(
                ErrorCode.INTERNAL, str(exc), retryable=True,
                status_code=503)
        except (KeyError, ValueError) as exc:
            return error_response(
                ErrorCode.INTERNAL,
                f"stored drawing is unreadable: {exc}",
                retryable=False,
                status_code=500,
            )
        if intake is not None:
            return deps.tenant_echo(
                with_envelope_fields({"intake": intake}), tenant)
        try:
            response = requests.post(
                f"{broker_client.broker_url()}/broker/extract",
                json={
                    "tenant_id": str(tenant),
                    "dwg": source_dwg,
                    "ledger_event_key": broker_client.extract_event_key(
                        str(tenant), source_dwg),
                },
                headers=broker_client.broker_headers(),
                timeout=600,
            )
            body = response.json()
        except (requests.ConnectionError, requests.Timeout, ValueError) as exc:
            return error_response(
                ErrorCode.BROKER_UNREACHABLE,
                f"APS broker extraction failed: {exc}",
                retryable=True,
                status_code=502,
            )
        if response.status_code >= 400:
            return JSONResponse(status_code=response.status_code, content=body)
        return deps.tenant_echo(body, tenant)
    if identity is None:
        # §19 (review round 1, BLOCKER): this offline branch used to IGNORE
        # `dwg` and serve the cached DEMO intake for ANY name — for an
        # uploaded drawing id that is fabricated data labeled as the user's
        # own. A non-default dwg now reads the tenant's own store (real
        # geometry for an extracted upload; ensure_demo_drawing's fail-closed
        # guards -> honest 404 for anything unextracted/unknown).
        import write_loop  # noqa: PLC0415 - lazy, keeps module import surface

        backend = write_loop.backend_for_tenant(str(tenant), aps_live=False)
        try:
            write_loop.ensure_demo_drawing(backend, str(tenant), dwg)
            _, intake = write_loop.read_intake(backend, str(tenant), dwg, "head")
        except write_loop.ProofStateUnreadable as exc:
            # Transport-unreadable proof state: the drawing exists; retryable.
            return error_response(ErrorCode.INTERNAL, str(exc),
                                  retryable=True, status_code=503)
        except (KeyError, ValueError) as exc:
            return error_response(ErrorCode.BAD_PARAMS, f"drawing unavailable: {exc}",
                                  retryable=False, status_code=404)
        return deps.tenant_echo(with_envelope_fields({"intake": intake}), tenant)
    return _cached_intake(tenant)


def _cached_intake(tenant):
    if not deps.DATA_FILE.exists():
        return error_response(ErrorCode.INTERNAL, f"cached intake not found: {deps.DATA_FILE}",
                              retryable=False, status_code=404)
    return deps.tenant_echo(with_envelope_fields({"intake": deps.load_cached_intake()}), tenant)
