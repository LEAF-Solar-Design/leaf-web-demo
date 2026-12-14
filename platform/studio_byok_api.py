"""HTTP routes for the New Studio BYO Anthropic key vault (P4-S6b). SECRET PATH.

    PUT    /api/studio/byok/key   owner write, TLS only; validate, seal, store
    GET    /api/studio/byok/key   org read; metadata only, no KMS call
    DELETE /api/studio/byok/key   owner write; physical delete
    GET    /api/studio/byok/settings   org read; model and effort, no key material
    PUT    /api/studio/byok/settings   owner write; allowlisted model and effort
    GET    /api/studio/byok/openrouter/usage   org read; OpenRouter usage numbers only

Contract: every response carries ``Cache-Control: no-store`` and metadata only
(``configured``, ``last4``, ``fingerprint_hmac``, ``updated_at``). No route
returns, logs or echoes the API key, and none calls
``studio_byok.decrypt_for_turn``. The PUT body is parsed by hand under a byte
cap instead of a pydantic model, because FastAPI's 422 validation envelope
echoes the offending input and would put a mistyped key into the response.
Unexpected failures answer a fixed 503 and log the exception class only (a
database error's detail can carry row values).
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from typing import Any, Dict

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import db, studio_byok, studio_openrouter_byok
from .deps import get_org_id, get_owner_write_org_id, require_auth_when_live

router = APIRouter()
LOGGER = logging.getLogger(__name__)

# A 512-character key in a one-field JSON object fits in well under 1 KiB.
MAX_BODY_BYTES = 4096
NO_STORE = {"Cache-Control": "no-store"}


def _respond(status_code: int, body: Dict[str, Any]) -> JSONResponse:
    return JSONResponse(body, status_code=status_code, headers=dict(NO_STORE))


def _fail(status_code: int, message: str) -> JSONResponse:
    return _respond(status_code, {"detail": message})


def _truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _insecure_transport(request: Request) -> bool:
    """Same fail-closed TLS rule as ``server/routers/sessions.py``.

    ``X-Forwarded-Proto`` counts only when ``LEAF_TRUST_FORWARDED_PROTO`` says a
    trusted proxy overwrites it; ``LEAF_ALLOW_INSECURE_CREDENTIAL`` is the
    explicit dev and test opt-out. Absent flags enforce TLS on the real scheme.
    """
    if _truthy_env("LEAF_ALLOW_INSECURE_CREDENTIAL"):
        return False
    scheme = request.url.scheme.lower()
    if _truthy_env("LEAF_TRUST_FORWARDED_PROTO"):
        forwarded = request.headers.get("x-forwarded-proto", "")
        if forwarded:
            scheme = forwarded.split(",")[0].strip().lower()
    return scheme != "https"


def _connect():
    """The pooled platform connection (idle on entry). A test seam."""
    return db.connection()


def _run(operation, org_id: uuid.UUID, *args: Any) -> JSONResponse:
    try:
        with _connect() as conn:
            result = operation(conn, org_id, *args)
    except studio_byok.ByokError as exc:
        return _fail(exc.status_code, exc.public_message)
    except Exception as exc:  # noqa: BLE001 - fixed answer, class-only log
        LOGGER.warning("studio byok vault failure: %s", type(exc).__name__)
        return _fail(503, studio_byok.ByokUnavailableError.public_message)
    return _respond(200, result)


async def _read_api_key(request: Request) -> Any:
    """Return the ``api_key`` field, or None for any malformed body."""
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_BODY_BYTES:
            return None
        raw.extend(chunk)
    try:
        body = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(body, dict) or set(body) != {"api_key"}:
        return None
    return body["api_key"]


@router.put("/studio/byok/key")
async def put_byok_key(request: Request,
                       org_id: uuid.UUID = Depends(get_owner_write_org_id),
                       _auth: Any = Depends(require_auth_when_live)):
    if _insecure_transport(request):
        return _fail(400, "an API key may only be sent over TLS (https)")
    api_key = await _read_api_key(request)
    if api_key is None:
        return _fail(422, 'body must be exactly {"api_key": "<key>"}')
    return await run_in_threadpool(_run, studio_byok.save_key, org_id, api_key)


@router.get("/studio/byok/key")
async def get_byok_key(org_id: uuid.UUID = Depends(get_org_id)):
    return await run_in_threadpool(_run, studio_byok.get_key_status, org_id)


@router.delete("/studio/byok/key")
async def delete_byok_key(org_id: uuid.UUID = Depends(get_owner_write_org_id),
                          _auth: Any = Depends(require_auth_when_live)):
    return await run_in_threadpool(_run, studio_byok.delete_key, org_id)


async def _read_settings_changes(request: Request) -> Any:
    """Parsed ``{model?, effort?}`` changes, or None for any malformed body.

    Hand-parsed under a byte cap like the key route, so FastAPI's 422 envelope
    never echoes input. Each present field is an allowlisted string or null.
    """
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_BODY_BYTES:
            return None
        raw.extend(chunk)
    try:
        body = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(body, dict) or not body or set(body) - {"model", "effort"}:
        return None
    return body


@router.get("/studio/byok/settings")
async def get_byok_settings(org_id: uuid.UUID = Depends(get_org_id)):
    return await run_in_threadpool(_run, studio_byok.get_settings, org_id)


@router.put("/studio/byok/settings")
async def put_byok_settings(request: Request,
                            org_id: uuid.UUID = Depends(get_owner_write_org_id),
                            _auth: Any = Depends(require_auth_when_live)):
    changes = await _read_settings_changes(request)
    if changes is None:
        return _fail(422, 'body must be {"model"?: <id|null>, "effort"?: <level|null>}')
    return await run_in_threadpool(_run, studio_byok.save_settings, org_id, changes)


async def _read_openrouter_exchange(request: Request) -> Any:
    """Hand-parsed ``{code, code_verifier}`` under a byte cap so 422 never echoes secrets."""
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_BODY_BYTES:
            return None
        raw.extend(chunk)
    try:
        body = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(body, dict) or set(body) != {"code", "code_verifier"}:
        return None
    return body["code"], body["code_verifier"]


@router.get("/studio/byok/openrouter")
async def get_openrouter_key(org_id: uuid.UUID = Depends(get_org_id)):
    if not studio_openrouter_byok.byok_enabled():
        return _fail(404, "Not found")
    return await run_in_threadpool(_run, studio_openrouter_byok.get_key_status, org_id)


@router.get("/studio/byok/openrouter/usage")
async def get_openrouter_usage(org_id: uuid.UUID = Depends(get_org_id),
                               _auth: Any = Depends(require_auth_when_live)):
    """Usage numbers for the main screen; the key is unsealed server-side only."""
    if not studio_openrouter_byok.byok_enabled():
        return _fail(404, "Not found")
    return await run_in_threadpool(_run, studio_openrouter_byok.key_usage, org_id)


@router.post("/studio/byok/openrouter/exchange")
async def exchange_openrouter_pkce(request: Request,
                                   org_id: uuid.UUID = Depends(get_owner_write_org_id),
                                   _auth: Any = Depends(require_auth_when_live)):
    if not studio_openrouter_byok.byok_enabled():
        return _fail(404, "Not found")
    if _insecure_transport(request):
        return _fail(400, "OpenRouter authorization may only be sent over TLS (https)")
    parsed = await _read_openrouter_exchange(request)
    if parsed is None:
        return _fail(422, 'body must be exactly {"code": "...", "code_verifier": "..."}')
    code, code_verifier = parsed
    return await run_in_threadpool(
        _run, studio_openrouter_byok.connect_pkce, org_id, code, code_verifier
    )


@router.delete("/studio/byok/openrouter")
async def delete_openrouter_key(org_id: uuid.UUID = Depends(get_owner_write_org_id),
                                _auth: Any = Depends(require_auth_when_live)):
    if not studio_openrouter_byok.byok_enabled():
        return _fail(404, "Not found")
    return await run_in_threadpool(_run, studio_openrouter_byok.delete_key, org_id)
