"""LocalLink device registry: owner-bound register, signed heartbeat, list, detect, revoke.

Every device belongs to one (tenant_id, owner_subject) pair taken from the
verified JWT context. Any device that is unknown, foreign or (for JWT-only
routes) revoked answers 404 `device_not_found`, never 403, so a caller can not
learn that another owner's device exists. Signed routes reuse the device
bridge's LEAF-DEVICE-V1 scheme (device_auth.canonical/_decode).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import re
import time
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool

import deps
import investor_demo
import link_device_store as store
from device_auth import _decode, canonical, raw_body
from lab_artifacts import StoreUnavailable

_NO_STORE = {"Cache-Control": "no-store"}
_LOG = logging.getLogger(__name__)
_SIGNING_HEADERS = ("x-leaf-device", "x-leaf-timestamp", "x-leaf-nonce", "x-leaf-signature")
SKEW_S = 60


class LinkError(HTTPException):
    def __init__(self, status: int, code: str):
        self.code = code
        super().__init__(status_code=status, detail="Link device request rejected")


class LinkRoute(APIRoute):
    """Keep registry errors local and code-shaped, including dependency failures."""
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                return await handler(request)
            except LinkError as exc:
                status, code = exc.status_code, exc.code
            except HTTPException as exc:
                status = exc.status_code
                code = {400: "invalid_request", 401: "unauthorized", 403: "forbidden",
                        404: "device_not_found", 409: "conflict", 413: "payload_too_large",
                        422: "invalid_payload", 429: "rate_limited"}.get(status, "service_unavailable")
            except RequestValidationError:
                status, code = 400, "invalid_request"
            except store.DeviceKeyInUse:
                status, code = 409, "device_key_in_use"
            except store.DeviceLimit:
                status, code = 409, "device_limit"
            except StoreUnavailable:
                status, code = 503, "service_unavailable"
            except ValueError:
                status, code = 422, "invalid_payload"
            except Exception as exc:
                # Exception text can contain credentials or raw JSON.
                _LOG.warning("link device registry unavailable exception_type=%s", type(exc).__name__)
                status, code = 503, "service_unavailable"
            return JSONResponse(status_code=status, content={"code": code}, headers=_NO_STORE)

        return handle


def _proto(request: Request) -> None:
    """X-Leaf-Link-Proto, when present, must name wire major 1."""
    values = request.headers.getlist("x-leaf-link-proto")
    if not values:
        return
    if len(values) != 1 or values[0].strip().split(".", 1)[0] != "1":
        raise LinkError(426, "link_upgrade_required")


router = APIRouter(prefix="/api/link/devices", route_class=LinkRoute, dependencies=[Depends(_proto)])


def _bearer(request: Request) -> None:
    values = request.headers.getlist("authorization")
    if len(values) != 1 or not re.fullmatch(r"Bearer [^\s,]+", values[0], re.I):
        raise LinkError(401, "unauthorized")
    if not deps.auth_live():
        raise LinkError(403, "forbidden")


def _owner_pair(context) -> tuple[str, str]:
    """The verified (tenant_id, subject) owner of this request; JWT accounts only."""
    if (not deps.auth_live() or not isinstance(context, deps.TenantContext)
            or context.authority_resolved is not True or context.verified_demo or context.backedge
            or investor_demo.is_investor_context(context)
            or not isinstance(context.subject, str) or not context.subject.strip()
            or not context.tenant_id.strip()):
        raise LinkError(403, "forbidden")
    return context.tenant_id, context.subject


def _context(_auth=Depends(_bearer), context=Depends(deps.require_active_tenant)):
    _owner_pair(context)
    return context


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _nonfinite(value):
    raise ValueError("nonfinite JSON")


async def _body(request: Request) -> dict:
    try:
        body = json.loads((await raw_body(request)).decode("utf-8"),
                          object_pairs_hook=_pairs, parse_constant=_nonfinite)
    except (ValueError, UnicodeError, RecursionError):
        raise LinkError(400, "invalid_request") from None
    if not isinstance(body, dict):
        raise LinkError(400, "invalid_request")
    return body


def _not_found():
    return LinkError(404, "device_not_found")


async def require_link_device(request: Request, context, device_id: str | None = None, *,
                              stream_body: bool = False) -> dict:
    """JWT owner + LEAF-DEVICE-V1 signature + ownership, for the registry and the relay.

    `context` is the verified deps.require_active_tenant context. The signing
    device comes from X-Leaf-Device; when `device_id` is given (a path
    parameter) it must name the same device. Foreign or unknown devices are
    404 `device_not_found`; the owner's own revoked or expired device is 401
    `device_revoked`.

    `stream_body=True` (the relay response upload) never reads the body: the
    signature covers the method, path, query, timestamp and nonce over the
    empty-body hash, and the streamed NDJSON is bound instead by the 43-char
    lease the harness issued to this device at claim.
    """
    _proto(request)
    tenant_id, subject = _owner_pair(context)
    body = b"" if stream_body else await raw_body(request)
    header_id = request.headers.get("X-Leaf-Device", "")
    try:
        for name in _SIGNING_HEADERS:
            if len(request.headers.getlist(name)) != 1:
                raise ValueError("duplicate signing header")
        UUID(header_id)
    except ValueError:
        raise LinkError(401, "signature_invalid") from None
    device = await run_in_threadpool(store.get_owned_device, tenant_id, subject, header_id)
    if device is None or (device_id is not None and store._uuid(device_id) != device["device_id"]):
        raise _not_found()
    if store.is_revoked(device):
        raise LinkError(401, "device_revoked")
    timestamp = request.headers.get("X-Leaf-Timestamp", "")
    nonce = request.headers.get("X-Leaf-Nonce", "")
    try:
        if not re.fullmatch(r"[0-9]{1,20}", timestamp):
            raise ValueError("invalid timestamp")
        _decode(nonce, 16)
        signature = _decode(request.headers.get("X-Leaf-Signature", ""), 64)
        public_key = store.load_public_key(device["public_key"])
    except ValueError:
        raise LinkError(401, "signature_invalid") from None
    now = time.time()
    if abs(now - int(timestamp)) > SKEW_S:
        raise LinkError(401, "signature_stale")
    target = request.scope.get("raw_path", request.scope["path"].encode("utf-8"))
    query = request.scope.get("query_string", b"")
    if query:
        target += b"?" + query
    try:
        public_key.verify(signature, canonical(request.method, target.decode("ascii"), timestamp, nonce, body))
    except (ValueError, UnicodeError, InvalidSignature):
        raise LinkError(401, "signature_invalid") from None
    remembered = await run_in_threadpool(store.remember_nonce, device["device_id"], nonce,
                                         datetime.fromtimestamp(now, timezone.utc))
    if remembered is None:
        raise LinkError(401, "device_revoked")
    if not remembered:
        raise LinkError(401, "signature_replay")
    return device


_REGISTER_KEYS = {"public_key", "label", "platform", "link_version", "link_api"}
_HEARTBEAT_REQUIRED = {"link_version", "link_api", "modules"}
_HEARTBEAT_KEYS = _HEARTBEAT_REQUIRED | {"endpoints", "tool_call_probe"}


@router.post("", status_code=201)
async def register(request: Request, context=Depends(_context)):
    tenant_id, subject = _owner_pair(context)
    body = await _body(request)
    if set(body) != _REGISTER_KEYS or any(not isinstance(body[key], str) for key in body) \
            or not 1 <= len(body["label"]) <= 64:
        raise LinkError(422, "invalid_payload")
    try:
        store.load_public_key(body["public_key"])
    except ValueError:
        raise LinkError(422, "invalid_payload") from None
    device = await run_in_threadpool(store.register_device, tenant_id, subject, body["public_key"],
                                     body["label"], body["platform"], body["link_version"], body["link_api"])
    return JSONResponse(status_code=201, content={"device_id": device["device_id"]}, headers=_NO_STORE)


@router.post("/{device_id}/heartbeat")
async def heartbeat(device_id: str, request: Request, context=Depends(_context)):
    tenant_id, subject = _owner_pair(context)
    device = await require_link_device(request, context, device_id)
    body = await _body(request)
    if not _HEARTBEAT_REQUIRED <= set(body) <= _HEARTBEAT_KEYS:
        raise LinkError(422, "invalid_payload")
    flag = await run_in_threadpool(store.heartbeat, tenant_id, subject, device["device_id"],
                                   body["link_version"], body["link_api"], body["modules"],
                                   body.get("endpoints"), body.get("tool_call_probe"))
    if flag is None:
        raise LinkError(401, "device_revoked")
    return JSONResponse(content={"detect_requested": flag}, headers=_NO_STORE)


def _view(row, now):
    return {
        "device_id": row["device_id"], "label": row["label"], "platform": row["platform"],
        "link_version": row["link_version"], "modules": row["modules"],
        "online": store.is_online(row, now), "last_seen": row["last_seen"],
        "revoked": store.is_revoked(row, now), "endpoints": row["endpoints"],
        "tool_call_probe": row["tool_call_probe"],
    }


@router.get("")
async def list_devices(context=Depends(_context)):
    tenant_id, subject = _owner_pair(context)
    rows = await run_in_threadpool(store.list_devices, tenant_id, subject)
    now = datetime.now(timezone.utc)
    return JSONResponse(content={"devices": [_view(row, now) for row in rows]}, headers=_NO_STORE)


@router.post("/{device_id}/detect")
async def detect(device_id: str, context=Depends(_context)):
    tenant_id, subject = _owner_pair(context)
    if not await run_in_threadpool(store.request_detect, tenant_id, subject, device_id):
        raise _not_found()
    return JSONResponse(content={"detect_requested": True}, headers=_NO_STORE)


@router.delete("/{device_id}", status_code=204)
async def revoke(device_id: str, context=Depends(_context)):
    tenant_id, subject = _owner_pair(context)
    if not await run_in_threadpool(store.revoke_device, tenant_id, subject, device_id):
        raise _not_found()
    return Response(status_code=204, headers=_NO_STORE)
