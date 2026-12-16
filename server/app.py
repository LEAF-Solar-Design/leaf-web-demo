"""
Leaf web demo — backend composition root (FastAPI).

STABLE FILE: after the STEP 0 router split, no sibling session restructures
this file; add routes to your OWN router (see routers/__init__.py ownership map)
and shared seams to deps.py.

Run (two processes; see README.md):
    cd server && APS_LIVE=0 uvicorn app:app --port 8130
    cd server && uvicorn broker:app --port 8140

Env:
    APS_LIVE=0  (default)  -> cached sample intake + pure-python tool logic
    APS_LIVE=1             -> tool runs route through the broker to APS DA
    APP_PORT=8130          -> port for `python app.py`
"""
# merge-queue smoke 2026-09-05: first queued merge on main; no behaviour change.
# merge-queue probe 2026-09-06: mq-review produced by CodeBuild (project leaf-mq-leaf-web-demo); no behaviour change.
# merge-queue probe 2026-09-06-2: mq-review produced by CodeBuild (project leaf-mq-leaf-web-demo); no behaviour change.
# merge-queue probe 2026-09-074: the full queue path (mq-review on the AWS-hosted runner, mq-prewarm through the CodeBuild prewarm build); no behaviour change.
from __future__ import annotations

import os
import json
import re
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.routing import iter_route_contexts
from starlette.routing import Match

import dependency_health
import demo_sessions
import investor_demo
import local_login
import deps
import conversations as conversation_crud
import ios_ship_provider as ios_ship_provider_client
import ios_ship_callback_listener
import ios_surface_bridge
import glug_routes
import jobs as job_store
import write_loop
from customization_flags import RolloutMode, mode as customization_mode
from customization_service import CustomizationService
from deployment_identity import release_source_identity
import customization_stage_worker
from envelopes import install_error_handlers, with_envelope_fields
from routers import (
    agent,
    author,
    builds as builds_router,
    campaign_mcp,
    campaigns,
    campaign_conversation,
    capabilities,
    change_to_live as change_to_live_router,
    checkpoints,
    conversations as conversations_router,
    deployment_identity,
    demand,
    drawings,
    solar_terrain,
    solar_tracker_rows,
    solar_modules,
    ios_ship,
    ios_ship_provider as ios_ship_provider_router,
    ios_surface,
    lab_router,
    estimator_surface,
    jobs as jobs_router,
    mcp_gateway,
    workspace_integrations_broker,
    workspace_integrations_plugin,
    integration_tools,
    device_tools,
    mcp_status,
    ops,
    ops_metrics,
    studio_trial_admin,
    platform_customize as platform_customize_router,
    prompt,
    search as search_router,
    session,
    sessions,
    skills,
    site,
    investor_demo as investor_exchange,
    telemetry,
    templates as templates_router,
    tenant,
    tenant_mcp,
    workspace_integrations,
    devices,
    device_relay,
    local_llm_relay,
    link_devices,
    tools,
    uploads,
    usage, overlay, cost as cost_router)
from routers import trial as trial_router
import studio_trial


class DemoSessionBoundaryMiddleware:
    """Reject demo credentials before routing, body reads, or other middleware.

    Only full route templates can match the shared
    allowlist; neither raw URL strings nor a mount prefix grants authority.
    """

    def __init__(self, app, router) -> None:
        self.app = app
        self.router = router

    @staticmethod
    def _route_template(scope):
        matches = [template for method, template, pattern in demo_sessions.DEMO_ROUTE_PATTERNS
                   if method == scope.get("method", "").upper()
                   and pattern.fullmatch(scope.get("path", ""))]
        # Ambiguous grants fail closed; routing must independently confirm the
        # selected template in require_demo_route after Starlette dispatches.
        return matches[0] if len(matches) == 1 else None

    async def __call__(self, scope, receive, send):
        if scope.get("type") in {"http", "websocket"}:
            refusal = _investor_route_boundary(scope, self.router)
            if refusal is not None:
                if scope["type"] == "websocket":
                    return await send({"type": "websocket.close", "code": 1008})
                return await refusal(scope, receive, send)
        # The exchange rejects all credential legs in their original form,
        # before either credential middleware can consume or replace one.
        if (scope.get("type") == "http" and scope.get("method") == "POST"
                and scope.get("path") == investor_exchange.PATH
                and any(k.lower() in investor_exchange.CREDENTIALS for k, _ in scope["headers"])):
            return await investor_exchange.credential_refusal()(scope, receive, send)
        if scope.get("type") in {"http", "websocket"} and any(
                key.lower() == b"x-demo-session"
                for key, _ in scope.get("headers", [])):
            template = self._route_template(scope)
            if (template is not None and scope["type"] == "http" and
                    (scope["method"].upper(), template) in demo_sessions.DEMO_ROUTE_ALLOWLIST):
                scope["demo_route_template"] = template
                await self.app(scope, receive, send)
                return
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                from envelopes import ErrorCode, error_response

                response = error_response(
                    ErrorCode.FORBIDDEN, "demo sessions have no application routes",
                    retryable=False, status_code=403)
                response.headers["Cache-Control"] = "no-store"
                await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _cors_origins() -> list[str]:
    """CORS allow-list, ENV-driven and default-deny in live-auth mode (F17).

    ``LEAF_CORS_ORIGINS`` — a comma-separated allow-list (e.g.
    ``https://app.leafdesign.ai,https://staging.leafdesign.ai``) — is
    authoritative in EVERY mode when set; blanks are trimmed out.

    When it is unset the fallback depends on the auth mode (``deps.auth_live()``,
    read at call time):
      * auth OFF (``LEAF_AUTH_LIVE=0`` — the local single-operator demo) → ``["*"]``
        so localhost dev keeps working (``allow_credentials`` stays ``False``, so a
        wildcard carries no cookie/credential risk).
      * auth ON  (``LEAF_AUTH_LIVE=1`` — live / public) → ``[]`` (DEFAULT-DENY): no
        bare ``*`` ever ships in live mode. The deploy config supplies the prod
        origin VALUE via ``LEAF_CORS_ORIGINS``.
    """
    raw = os.environ.get("LEAF_CORS_ORIGINS", "").strip()
    if raw:
        return [o.strip() for o in raw.split(",") if o.strip()]
    # env unset: bare "*" ONLY when auth is off (local demo); default-deny when live.
    return ["*"] if not deps.auth_live() else []


def _investor_route_boundary(scope, router):
    if os.environ.get("LEAF_INVESTOR_DEMO_ENABLED") != "1" or not deps.auth_live():
        return None
    headers = scope.get("headers", ())
    authorizations = [value.decode("latin-1") for name, value in headers
                      if name.lower() == b"authorization"]
    for authorization in authorizations:
        parts = authorization.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            header, peek = investor_demo.peek_unverified(parts[1].strip())
            if investor_demo.is_investor_token(header, peek):
                break
    else:
        return None

    # Match the first full route before CORS, credential translation or body
    # parsing can answer. The verifier independently checks the dispatched route.
    detail = "investor demo sessions cannot use this route"
    if scope["type"] == "http" and scope["method"] == "GET":
        template = next((route.path for route in iter_route_contexts(router.routes)
                         if route.matches(scope)[0] == Match.FULL), None)
        if ("GET", template) in investor_demo.ROUTE_ALLOWLIST:
            if len(authorizations) == 1 and not any(
                    name.lower() == b"x-dispatch-secret" for name, _ in headers):
                return None
            detail = "ambiguous investor demo credentials"
    from envelopes import ErrorCode, error_response
    response = error_response(ErrorCode.FORBIDDEN, detail, retryable=False, status_code=403)
    response.headers["Cache-Control"] = "no-store"
    return response


app = FastAPI(title="Leaf Web Demo — Lane D backend", version="1.0.0")
app.add_middleware(investor_demo.RequestContextMiddleware)

_customization_worker_stop: threading.Event | None = None
_customization_worker_threads: list[threading.Thread] = []
_campaign_release_worker_stop: threading.Event | None = None
_campaign_release_worker_thread: threading.Thread | None = None
_campaign_release_worker_lock = threading.Lock()
_ios_callback_tls_server: ios_ship_callback_listener.CallbackTlsServer | None = None


@app.on_event("startup")
def initialize_investor_demo() -> None:
    try:
        investor_demo.provision_at_startup()
    except Exception:
        pass


@app.on_event("startup")
def initialize_job_runtime() -> None:
    """Validate authority, then recover durable work without a new submission."""
    import platform_link

    platform_link.validate_postgres_startup()
    job_store.validate_store_startup()
    # Keep executor ownership, submitted-row recovery and the reaper under the
    # existing per-process startup lock in ensure_started().
    job_store.ensure_started()


@app.on_event("startup")
def initialize_glug_mushy_control() -> None:
    """Fail startup closed when the durable Glug control rail is enabled."""
    if os.environ.get("GLUG_MUSHY_ENABLED", "").strip().lower() == "true":
        glug_routes.initialize_services()


@app.on_event("shutdown")
def stop_glug_mushy_control() -> None:
    glug_routes.shutdown_services()


@app.on_event("startup")
def initialize_ios_ship_provider() -> None:
    """Mount one HTTP dispatch and its callback verifier, or fail closed."""
    config = ios_ship_provider_client.ProviderConfig.from_environment()
    adapter = (ios_ship_provider_client.HttpProviderDispatch(config)
               if config is not None else None)
    ios_ship.set_dispatch(adapter.dispatch if adapter is not None else None)
    ios_ship.set_provider_readiness(adapter.readiness if adapter is not None else None)
    ios_ship.set_provider_catalog(adapter.source_catalog if adapter is not None else None)
    ios_ship_provider_router.set_config(config)


@app.on_event("startup")
def start_ios_ship_callback_tls() -> None:
    """Serve only provider callbacks on the private TLS listener when configured."""
    config = ios_ship_callback_listener.CallbackTlsConfig.from_environment()
    if config is None:
        return
    callback_app = FastAPI(title="Leaf iOS ship private callbacks")
    callback_app.include_router(ios_ship_provider_router.router)
    callback_app.add_middleware(DemoSessionBoundaryMiddleware, router=callback_app.router)
    global _ios_callback_tls_server
    _ios_callback_tls_server = ios_ship_callback_listener.CallbackTlsServer(callback_app, config)
    _ios_callback_tls_server.start()


@app.on_event("shutdown")
def stop_ios_ship_callback_tls() -> None:
    global _ios_callback_tls_server
    if _ios_callback_tls_server is not None:
        _ios_callback_tls_server.stop()
    _ios_callback_tls_server = None


@app.on_event("startup")
def recover_session_request_journal() -> None:
    """Settle ambiguous execution and resume durable P5a queue rows."""
    import request_journal
    import turn_runner

    request_journal.validate_startup()
    turn_runner.recover_queued_turns()


@app.on_event("startup")
def initialize_customization_store() -> None:
    """SQLite coordination is intentionally a single-process deployment."""
    if (
        customization_mode("LEAF_CUSTOMIZATION_R5_MODE") is RolloutMode.OFF
        and customization_mode("LEAF_CUSTOMIZATION_R6_MODE") is RolloutMode.OFF
    ):
        return
    if not deps.auth_live():
        raise RuntimeError("customization requires live authentication")
    CustomizationService.configured()
    if os.environ.get("LEAF_CUSTOMIZATION_STAGE_WORKER_DISABLED", "0") == "1":
        return
    global _customization_worker_stop, _customization_worker_threads
    if any(thread.is_alive() for thread in _customization_worker_threads):
        return
    _customization_worker_stop = threading.Event()
    _customization_worker_threads = customization_stage_worker.start_workers(_customization_worker_stop)


@app.on_event("shutdown")
def stop_customization_stage_worker() -> None:
    global _customization_worker_stop, _customization_worker_threads
    if _customization_worker_stop is not None:
        _customization_worker_stop.set()
    deadline = time.monotonic() + 2.0
    for thread in _customization_worker_threads:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
    _customization_worker_stop = None
    _customization_worker_threads = []


@app.on_event("startup")
def initialize_campaign_release_worker() -> None:
    """One recovery loop per live PostgreSQL process; legacy modes stay inert."""
    import platform_link
    import campaign_release_worker

    if not deps.auth_live() or os.environ.get("LEAF_CAMPAIGN_RELEASE_WORKER_DISABLED", "0") == "1":
        return
    try:
        if job_store.job_store_mode() != "postgres" or not (
                platform_link._db_configured() or platform_link.postgres_startup_required()):
            return
    except Exception as exc:
        print(f"[campaign-release-worker] startup unavailable: {type(exc).__name__}", file=sys.stderr)
        return
    global _campaign_release_worker_stop, _campaign_release_worker_thread
    with _campaign_release_worker_lock:
        if _campaign_release_worker_thread is not None and _campaign_release_worker_thread.is_alive():
            return
        _campaign_release_worker_stop = threading.Event()
        _campaign_release_worker_thread = threading.Thread(
            target=campaign_release_worker.serve,
            kwargs={"stop_event": _campaign_release_worker_stop},
            name="campaign-release-worker", daemon=True,
        )
        _campaign_release_worker_thread.start()


@app.on_event("shutdown")
def stop_campaign_release_worker() -> None:
    global _campaign_release_worker_stop, _campaign_release_worker_thread
    with _campaign_release_worker_lock:
        thread = _campaign_release_worker_thread
        if _campaign_release_worker_stop is not None:
            _campaign_release_worker_stop.set()
    if thread is not None:
        thread.join(timeout=2.0)
    with _campaign_release_worker_lock:
        # Keep a still-stopping worker registered so another startup cannot
        # create a second owner before the first one has left its runtime call.
        if _campaign_release_worker_thread is thread and (thread is None or not thread.is_alive()):
            _campaign_release_worker_stop = None
            _campaign_release_worker_thread = None

_lab_worker = None
_lab_worker_lock = threading.Lock()


@app.on_event("startup")
def initialize_lab_worker() -> None:
    global _lab_worker
    try:
        if not deps.auth_live() or os.environ.get("LEAF_LAB_WORKER_DISABLED") == "1":
            return
        import lab_run_store
        from lab_worker import LabWorker

        if (lab_run_store.store_mode() != "postgres"
                and os.environ.get("LEAF_LAB_WORKER_SQLITE_SINGLE_PROCESS") != "1"):
            return
        with _lab_worker_lock:
            if _lab_worker is None:
                worker = LabWorker()
                worker.start()
                _lab_worker = worker
    except Exception as exc:
        print(f"[lab-worker] startup unavailable: {type(exc).__name__}", file=sys.stderr)


@app.on_event("shutdown")
def stop_lab_worker() -> None:
    global _lab_worker
    with _lab_worker_lock:
        if _lab_worker is not None:
            _lab_worker.stop(timeout_s=2.0)
            # A stopped executor cannot be restarted; retain it while any old
            # task still occupies a process slot.
            if all(run.future is None or run.future.done() for run in _lab_worker._runs.values()):
                _lab_worker = None


_trial_sweeper_stop: threading.Event | None = None


@app.on_event("startup")
def start_trial_sweeper() -> None:
    """Settle abandoned guest-trial holds at the full hold (P4-S3a crash
    backstop). On by default every 120 s (LEAF_TRIAL_SWEEP_INTERVAL_S unset);
    only an explicit LEAF_TRIAL_SWEEP_INTERVAL_S=0 turns it off."""
    global _trial_sweeper_stop
    try:
        stop = threading.Event()
        if studio_trial.start_sweeper(stop) is not None:
            _trial_sweeper_stop = stop
    except Exception as exc:
        print(f"[studio-trial] sweeper unavailable: {type(exc).__name__}", file=sys.stderr)


@app.on_event("shutdown")
def stop_trial_sweeper() -> None:
    global _trial_sweeper_stop
    if _trial_sweeper_stop is not None:
        _trial_sweeper_stop.set()
        _trial_sweeper_stop = None


FREE_GRANT_ADMIT_INTERVAL_ENV = "LEAF_STUDIO_FREE_GRANT_ADMIT_INTERVAL_S"
DEFAULT_FREE_GRANT_ADMIT_INTERVAL_S = 120
MIN_FREE_GRANT_ADMIT_INTERVAL_S = 30
MAX_FREE_GRANT_ADMIT_INTERVAL_S = 86400
_free_grant_admit_stop: threading.Event | None = None


def free_grant_admit_interval_s() -> int:
    """LEAF_STUDIO_FREE_GRANT_ADMIT_INTERVAL_S: default 120, floor 30; only an
    explicit "0" turns the admission loop off. An unparseable or out-of-range
    value falls back to the default (fails toward admitting the queue)."""
    raw = (os.environ.get(FREE_GRANT_ADMIT_INTERVAL_ENV) or "").strip()
    if raw.isdigit() and int(raw) <= MAX_FREE_GRANT_ADMIT_INTERVAL_S:
        value = int(raw)
        return 0 if value == 0 else max(value, MIN_FREE_GRANT_ADMIT_INTERVAL_S)
    return DEFAULT_FREE_GRANT_ADMIT_INTERVAL_S


@app.on_event("startup")
def start_free_grant_admission() -> None:
    """Free AI grant daily-cap waitlist admission (S4) on its own loop and stop
    event, independent of the guest trial sweep: admits queued accounts FIFO
    once the cap refreshes or is raised. Started only while the grant is
    enabled; LEAF_STUDIO_FREE_GRANT_ADMIT_INTERVAL_S=0 disables only this loop.
    A tick failure is logged (class name only) and never stops the loop."""
    global _free_grant_admit_stop
    try:
        import studio_paid_turns  # noqa: PLC0415

        if _free_grant_admit_stop is not None or not studio_paid_turns.free_grant_enabled():
            return
        interval = free_grant_admit_interval_s()
        if interval <= 0:
            return
        stop = threading.Event()

        def loop() -> None:
            while not stop.wait(interval):
                try:
                    studio_paid_turns.admit_waitlisted_tick()
                    import studio_trial_email  # noqa: PLC0415

                    studio_trial_email.send_pending()
                except Exception as exc:  # noqa: BLE001 - next tick retries
                    print(f"[free-grant] waitlist admission failed: {type(exc).__name__}",
                          file=sys.stderr)

        threading.Thread(target=loop, name="studio-free-grant-admission", daemon=True).start()
        _free_grant_admit_stop = stop
    except Exception as exc:
        print(f"[free-grant] admission loop unavailable: {type(exc).__name__}", file=sys.stderr)


@app.on_event("shutdown")
def stop_free_grant_admission() -> None:
    global _free_grant_admit_stop
    if _free_grant_admit_stop is not None:
        _free_grant_admit_stop.set()
        _free_grant_admit_stop = None


# §19: byte-counting wall on the upload route — bounds multipart pre-parse
# disk use in-process (chunked bodies included); see UploadBodyLimitMiddleware.
# Registered BEFORE CORSMiddleware so CORS wraps it (last-added = outermost):
# the limiter's own 413 then carries CORS headers for permitted origins.
import guest_uploads as _guest_uploads_mw  # noqa: E402

app.add_middleware(_guest_uploads_mw.UploadBodyLimitMiddleware)
# Same idea for converse messages, which carry inline image bytes: bound the
# stream before FastAPI reads it, and let FastAPI still do the parsing.
from routers import sessions as _sessions_mw  # noqa: E402

app.add_middleware(_sessions_mw.MessageBodyLimitMiddleware)
app.add_middleware(mcp_gateway.McpAuthorityBodyLimitMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),  # F17: env-driven allow-list, default-deny in live-auth
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    # W4g-2 (engine reach): the DXF route's answer carries the version, the
    # head and the leg it took as headers, plus an ETag for the 304 path. A
    # cross-origin page (a split web/API deployment, the local proof stack)
    # only sees them when they are exposed; the client falls back to the head
    # it already holds, but the ETag round trip needs the real header.
    # The Solar artifact download answers its artifact id as a header the browser
    # client checks before it keeps the bytes, so a cross-origin page refuses
    # every artifact unless it is exposed.
    expose_headers=[
        "ETag", "X-Leaf-Version", "X-Leaf-Head", "X-Leaf-Dxf-Source", "X-Leaf-Artifact-Id",
        "X-Leaf-Source-Commit", "X-Leaf-Source-Path",
    ],
)
install_error_handlers(app)

app.include_router(session.router)
app.include_router(sessions.router)  # sessions wire spec (S2): POST /api/sessions, .../messages, .../stream, .../transcript
app.include_router(checkpoints.router)  # session checkpoint metadata
app.include_router(conversation_crud.router)  # project conversation CRUD
app.include_router(conversations_router.router)  # B-C2: conversation message write path (POST .../messages)
app.include_router(skills.router)
app.include_router(agent.router)  # S4: POST /api/agent/approvals/{confirmation_id} (record-only)
app.include_router(tools.router)
app.include_router(jobs_router.router)
app.include_router(builds_router.router)  # slice 11a: GET /api/builds, one record shape over the broker, fleet and fold lanes
app.include_router(capabilities.router)
app.include_router(mcp_status.router)
app.include_router(mcp_gateway.router)
app.include_router(workspace_integrations_broker.router)
app.include_router(workspace_integrations_plugin.router)
app.include_router(integration_tools.router)
app.include_router(device_tools.router)
app.include_router(deployment_identity.router)
app.include_router(demand.router)  # public waitlist capture, no auth required
app.include_router(author.router)
app.include_router(platform_customize_router.router)  # W14 admin self-edit lane (R7): admin-tier + internal-mode gated, branch-only
app.include_router(drawings.router)  # M2 write loop: versioned drawing endpoints
from routers import project_drawings  # noqa: E402
app.middleware("http")(project_drawings.no_store_responses)
app.include_router(project_drawings.router)
from routers import drawing_comments  # noqa: E402
app.include_router(drawing_comments.router)  # COL-02 shared drawing comment pins
from routers import x07_profiles  # noqa: E402
app.middleware("http")(x07_profiles.no_store_responses)
app.include_router(x07_profiles.router)
from routers import project_physical  # noqa: E402
app.include_router(project_physical.router)
app.include_router(solar_terrain.router)  # Head-bound Ground terrain preview operations
app.include_router(solar_tracker_rows.router)
app.include_router(solar_modules.router)
app.include_router(prompt.router)  # M3: NL prompt router (MATRIX gap #2 — one prompt box -> lanes)
app.include_router(search_router.router)  # slice 10c: GET /api/search, the bar's find-scope index
app.include_router(usage.router)  # UI wave 1: per-tenant spend/quota meter (GET /api/usage)
app.include_router(cost_router.router)  # TCM-09a: the caller's view of the monthly resource share ledger (GET /api/cost)
app.include_router(ops.router)  # UI wave 2: ops surface (role-gated tenant spend + kill-switch proxy)
app.include_router(studio_trial_admin.router)
app.include_router(__import__("routers.engine_changes", fromlist=["router"]).router)
app.include_router(__import__("routers.lab_mirror_ops", fromlist=["router"]).router)  # SEL-316b: operator-only Lab git mirror enable (X-Ops-Secret)
app.include_router(ops_metrics.router)  # APS observability read-API: fleet metrics + in-flight tail + ledger<->job drill-down (X-Ops-Secret)
app.include_router(tenant.router)  # wave 4: per-tenant Claude grant linking (proxy to harness store)
app.include_router(tenant_mcp.router)  # slice 8b: tenant MCP server registry (server-side OAuth connect)
app.include_router(workspace_integrations.router)
app.include_router(devices.router)  # Device bridge: tenant management and signed outbound agent polling
app.include_router(device_relay.router)
app.include_router(local_llm_relay.router)
app.include_router(link_devices.router)  # LocalLink per-user device registry (owner-bound, LEAF-DEVICE-V1 signed heartbeat)
app.include_router(site.router)  # public site-facing namespace for the leaf_website Next app (/api/site/*)
app.include_router(investor_exchange.router)
app.include_router(uploads.router)  # §19 guest/account drawing uploads (+ /api/site/guest-upload-policy in site.router)
app.include_router(trial_router.router)  # New Studio P4-S3a guest trial: signed cookie, one bound workspace, metered turns
app.include_router(telemetry.router)  # P2 product-event ingest (always 202; identity server-stamped; docs/PLATFORM_TELEMETRY.md)
app.include_router(templates_router.router)  # Wave C solar template beta, fail-closed behind LEAF_SOLAR_TEMPLATE_BETA_ENABLED
app.include_router(overlay.router)  # T1 runtime overlay: propose a preview, decide it, read the resolved tokens
app.include_router(ios_ship.router)  # Wave D one-shot iOS: readiness, one reviewed idempotent launch, status, receipt
app.include_router(lab_router.router)  # SEL-003: Lab surface behind LEAF_LAB_SURFACE_ENABLED
app.include_router(estimator_surface.router)
app.include_router(campaigns.router)
app.include_router(campaign_conversation.router)
app.include_router(campaign_mcp.router)
app.include_router(ios_ship_provider_router.router)  # internal provider callbacks, bearer-file auth only
app.include_router(ios_surface.router)  # Wave D consume-only iOS readiness surface, fail-closed behind LEAF_IOS_SURFACE_ENABLED (GET /api/ios-surface/status refuses 404 while off)
# slice 12a: GET /api/change-class (repo + shape -> delivery ladder, a pure
# function of the caller's own strings) + GET /api/receipts (the receipts that
# exist). Mounted unconditionally because the ADMISSION is per scope inside the
# router, not per mount: /api/receipts?scope=job: is tenant data bound to the
# caller, while scope=pr:/tree:/train read this repository's private CI state
# with the platform's own credential and require the platform_customize
# entitlement, the same gate GET /api/platform/source runs.
app.include_router(change_to_live_router.router)
app.include_router(glug_routes.router)
# SOURCE SEAM (ios_surface): fn({tenant_id, project_id, revision}) -> a sanitized
# leaf.ios-ship-surface.v1 dict. Wired to the INTERIM in-repo projection of the
# live ship-lane store (ios_surface_bridge), which reads readiness, the newest
# execution for the revision, and its TestFlight receipt. The bridge derives
# readiness.launchable from a TERMINAL BUILD EXISTING, never from ios_ship's
# launch eligibility -- the two spellings of "launchable" mean opposite things
# and copying it through would render "iOS app Ready" before any build had run.
# An external Apple pipeline can supersede this by re-calling
# set_contract_source(fn) with its own reader; nothing else has to change. No
# Apple credential ever reaches this consumer -- the bridge returns only the
# three published categories, and validate_contract fails the whole contract
# closed on any secret-shaped key or value.
ios_surface.set_contract_source(ios_surface_bridge.contract_source)

# §19 retention promise-keeper: the purge daemon deletes expired guest drawings
# at their STAMPED expiry. It starts by default even when
# LEAF_GUEST_UPLOADS_ENABLED=0 stops NEW uploads, because existing retention
# promises must still be kept. LEAF_GUEST_PURGE_DISABLED=1 is reserved for the
# pytest process. A sweep failure logs and retries; it never kills the app.
import guest_uploads  # noqa: E402

# Validate an explicit shared upload authority before serving traffic. The
# database connection remains lazy, but an invalid or unsafe selector cannot
# degrade to per-process state.
guest_uploads.upload_store_mode()
write_loop.blob_store_mode()
guest_uploads.start_purge_daemon()


# --- platform Project/Job router (org-scoped persistence; platform/README.md) --- #
# Loaded under the `leaf_platform` alias because the directory name shadows the
# stdlib `platform` module (mechanism mirrors platform/tests/conftest.py).
# Mounted LAST deliberately: the async spine keeps precedence on
# GET /api/jobs/{job_id}; the platform Job row is served via
# /api/projects/{project_id}/jobs. DB connects lazily (DATABASE_URL env or
# platform/.env.local); import failure only logs — the demo runs without it.
def _mount_platform_router() -> None:
    import importlib.util
    from pathlib import Path

    pkg_dir = Path(__file__).resolve().parent.parent / "platform"
    try:
        import platform_link

        platform_link.validate_postgres_startup()
        job_store.validate_store_startup()
        if "leaf_platform" not in sys.modules:
            spec = importlib.util.spec_from_file_location(
                "leaf_platform", pkg_dir / "__init__.py",
                submodule_search_locations=[str(pkg_dir)])
            mod = importlib.util.module_from_spec(spec)
            sys.modules["leaf_platform"] = mod
            spec.loader.exec_module(mod)
        from leaf_platform.api import router as platform_router
        app.include_router(platform_router)
        print("[leaf-demo] platform router mounted (/api/projects, /api/orgs)")
    except Exception as exc:  # pragma: no cover - env-dependent
        if platform_link.postgres_startup_required():
            raise RuntimeError("required platform PostgreSQL startup check failed") from exc
        print(f"[leaf-demo] platform router NOT mounted: {exc}", file=sys.stderr)


_mount_platform_router()

# P8 uses the same non-colliding ``leaf_platform`` package alias established by
# the platform mount. Import its private coordination router only afterwards.
from routers import project_repository_edit as project_repository_edit_router  # noqa: E402

app.include_router(project_repository_edit_router.router)
import browser_static_build_recheck  # noqa: E402
from routers import browser_project  # noqa: E402
app.middleware("http")(browser_project.no_store_responses)
app.include_router(browser_project.router)
if browser_static_build_recheck.enabled():
    app.include_router(browser_static_build_recheck.router)
from routers import native_project  # noqa: E402
app.middleware("http")(native_project.no_store_responses)
app.include_router(native_project.router)


# --- operator control plane (contract/OPERATOR.md; Wave 1, dark by default) --- #
# Mounted ONLY when LEAF_OPERATOR_ENABLED=1: the release sequence merges the
# foundations behind a disabled flag, and the contract freeze gate
# (tests/test_operator_vocab_freeze.py) proves a default app registers no
# /api/operator route. A mount failure with the flag ON raises — a half-mounted
# operator surface must never boot.
def _mount_operator_router() -> None:
    if os.environ.get("LEAF_OPERATOR_ENABLED", "").strip() != "1":
        return
    from routers import operator_sessions as operator_sessions_router
    from routers import operator_runbooks as operator_runbooks_router
    from routers import operator_overlay as operator_overlay_router
    from routers import operator_secrets as operator_secrets_router
    from routers import operator_credential as operator_credential_router
    from routers import operator_external as operator_external_router
    from routers import operator_release as operator_release_router
    from routers import operator_worker as operator_worker_router

    app.include_router(operator_sessions_router.router)
    # Browser tenant controls share the operator feature gate. Their bearer
    # authority lives in the app, while the always-mounted /api/ops service
    # surface keeps its separate server-side credential contract.
    app.include_router(ops.operator_router)
    # Lane F reversible runbooks. Write actions are always-confirm and gated by
    # a one-use authority; they ship dark (enabled:false in operator_policy.json)
    # so mounting the routes grants nothing until an operator enables an action.
    app.include_router(operator_runbooks_router.router)
    app.include_router(operator_overlay_router.router)
    # Secret broker read surface: handle metadata only (never a value); the
    # broker is fail-closed (no minter registered by default).
    app.include_router(operator_secrets_router.router)
    # Credential-rotation runbook (O4): always-confirm, broker-verified
    # non-production precondition; rotation is DARK (no rotator registered).
    app.include_router(operator_credential_router.router)
    # External-write runbook (O5): always-confirm, allowlisted non-production
    # destination + broker-scoped token; DARK (no adapter ships, no minter).
    app.include_router(operator_external_router.router)
    # Staging release runbook (O6): always-confirm, STAGING ONLY, immutable
    # candidate per source SHA; DARK (no stager registered). Never reaches prod.
    app.include_router(operator_release_router.router)
    # Operator worker dispatch (Lane D, O2/O3): capability-only handler that
    # forwards a BOUNDED job over the secret-gated app->harness hop to the
    # isolated disposable worker. It never executes commands in this process,
    # and the harness side ships dark (501 until an isolating substrate is wired).
    app.include_router(operator_worker_router.router)
    print("[leaf-demo] operator control plane mounted (/api/operator/*)")


_mount_operator_router()


# One-time identity provisioning rail. Its dedicated flag is intentionally
# independent of LEAF_OPERATOR_ENABLED, so enabling this route does not expose
# the wider operator control plane and enabling that plane does not expose this
# mutation.
def _mount_operator_identity_binding_router() -> None:
    if os.environ.get(
            "LEAF_OPERATOR_IDENTITY_BINDING_ENABLED", "").strip() != "1":
        return
    from routers import operator_identity_bindings

    app.include_router(operator_identity_bindings.router)
    print("[leaf-demo] operator identity binding rail mounted")


_mount_operator_identity_binding_router()


def _drawing_mutation_fence_state() -> str:
    """Report the live shared-fence state without changing liveness."""
    configured = os.environ.get(
        "LEAF_DRAWING_MUTATIONS_FENCE_FILE", ""
    ).strip()
    if not configured:
        return "unconfigured"
    try:
        value = Path(configured).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return "unreadable"
    return {"0": "closed", "1": "open"}.get(value, "invalid")


def _ecs_task_definition_arn() -> str:
    base = os.environ.get("ECS_CONTAINER_METADATA_URI_V4", "")
    if not re.fullmatch(r"http://169\.254\.170\.2/v4/[A-Za-z0-9_-]+", base):
        return "unconfigured"
    try:
        with urllib.request.urlopen(f"{base}/task", timeout=1) as response:
            metadata = json.loads(response.read(65536))
        task = re.fullmatch(
            r"arn:aws:ecs:(?P<region>[a-z0-9-]+):(?P<account>[0-9]{12}):"
            r"task/(?:(?:[A-Za-z0-9_-]+)/)?[0-9a-f-]+",
            str(metadata.get("TaskARN", "")),
        )
        family = str(metadata.get("Family", ""))
        revision = str(metadata.get("Revision", ""))
        if task is None or not re.fullmatch(r"[A-Za-z0-9_-]+", family):
            return "unavailable"
        if not revision.isdigit() or int(revision) < 1:
            return "unavailable"
        return (
            f"arn:aws:ecs:{task.group('region')}:{task.group('account')}:"
            f"task-definition/{family}:{revision}"
        )
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return "unavailable"


@app.get("/api/health")
def health() -> Dict[str, Any]:
    identity = release_source_identity()
    return with_envelope_fields({
        "ok": True,
        "aps_live": deps.APS_LIVE,
        "data_file_present": deps.DATA_FILE.exists(),
        "engine_registry_present": deps.ENGINE_REGISTRY.exists(),
        "da_client_present": (deps.DA_DIR / "client.py").exists(),
        # Liveness is process-scoped. Do not select the default tenant here:
        # authored mode can correctly have no effective catalog for that tenant
        # yet, and that request-scoped state must not make the process unhealthy.
        "n_tools": len(deps.shared_tools()),
        "n_authored": len(deps._AUTHORED),
        "source_sha": os.environ.get("LEAF_SOURCE_SHA", "unknown"),
        "release_source_sha": identity["release_source_sha"],
        "source_identity": identity["source_identity"],
        "drawing_mutation_fence_state": _drawing_mutation_fence_state(),
        "drawing_store_authority": os.environ.get(
            "LEAF_DRAWING_STORE", "legacy"
        ).strip().lower(),
        "upload_store_authority": os.environ.get(
            "LEAF_UPLOAD_STORE", "legacy"
        ).strip().lower(),
        "task_definition_arn": _ecs_task_definition_arn(),
    })


def _ready_environment() -> str | None:
    from deployment_identity import deployment_identity

    try:
        return deployment_identity(os.environ).get("environment")
    except (ValueError, TypeError, RecursionError):
        return None


@app.get("/api/ready")
def ready() -> JSONResponse:
    report = dependency_health.readiness_report()
    report["environment"] = _ready_environment()
    return JSONResponse(
        status_code=200 if report["ready"] else 503,
        content=with_envelope_fields(report, degraded_mode=report["status"] != "ready"),
    )


from routers import integration_browser, service_browser_auth
from service_browser_sessions import ServiceBrowserSessionMiddleware

app.include_router(service_browser_auth.router)
app.include_router(integration_browser.router)
app.include_router(local_login.router)
app.add_middleware(ServiceBrowserSessionMiddleware)

# Keep the demo boundary outside all credential handling and CORS. Only the
# workspace refusal and OAuth query redaction may precede it.
app.add_middleware(DemoSessionBoundaryMiddleware, router=app.router)
app.add_middleware(workspace_integrations.CallbackPrivacy, routers=(
    workspace_integrations.router, workspace_integrations_plugin.router, workspace_integrations_broker.router,
))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=os.environ.get("LEAF_BIND_HOST") or "0.0.0.0",
                port=int(os.environ.get("APP_PORT", "8130")))
