"""Outbound LocalLink long poll and streamed reply, bound to the live JWT owner
and to one owned, signed LocalLink device (slot key tenant, subject, device)."""
from __future__ import annotations

import asyncio
import os
import re
from typing import AsyncIterator

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

import broker_client
import deps
import investor_demo
from routers import link_devices


class _RelayRoute(APIRoute):
    """Render LocalLink device errors as the S1 `{code}` body; others unchanged."""
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                return await handler(request)
            except link_devices.LinkError as exc:
                return JSONResponse(status_code=exc.status_code, content={"code": exc.code},
                                    headers={"Cache-Control": "no-store"})

        return handle


router = APIRouter(prefix="/api/local-llm/relay", route_class=_RelayRoute)
MAX_UPLOAD = 32 * 1024 * 1024


def _bearer(request: Request) -> None:
    values = request.headers.getlist("authorization")
    if len(values) != 1 or not re.fullmatch(r"Bearer [^\s,]+", values[0], re.I):
        raise HTTPException(401, "Bearer required")
    if not deps.auth_live():
        raise HTTPException(403, "Live authentication required")


def _owner(_auth=Depends(_bearer), context=Depends(deps.require_active_tenant)) -> dict[str, str]:
    if (not isinstance(context, deps.TenantContext)
            or context.authority_resolved is not True or context.verified_demo or context.backedge
            or investor_demo.is_investor_context(context)
            or not isinstance(context.subject, str) or not context.subject.strip()
            or not context.tenant_id.strip()):
        raise HTTPException(403, "Verified owner required")
    return {"tenantId": context.tenant_id, "subject": context.subject}


def _device_owner(stream_body: bool):
    """Owner checks first, then the LEAF-DEVICE-V1 signature of an owned device.

    Claim signs its (empty) body. The response upload is streamed, so its
    signature covers the empty-body hash and the NDJSON is bound by the lease
    issued at claim. Unknown or foreign devices are 404 `device_not_found`.
    """
    async def dependency(request: Request, owner=Depends(_owner),
                         context=Depends(deps.require_active_tenant)) -> dict[str, str]:
        device = await link_devices.require_link_device(request, context, stream_body=stream_body)
        return {**owner, "deviceId": device["device_id"]}

    return dependency


async def _forward(path: str, owner: dict[str, str], *, lease: str | None = None,
                   content: AsyncIterator[bytes] | None = None) -> Response:
    base = (os.environ.get("LEAF_CONVERSE_HARNESS_URL")
            or os.environ.get("LEAF_AUTHOR_HARNESS_URL") or "").rstrip("/")
    headers = broker_client.harness_headers()
    if not base or not headers.get("X-Harness-Secret"):
        raise HTTPException(503, "Relay unavailable")
    url = f"{base}/internal/local-llm/relay/{path}"
    if lease is not None:
        headers.update({"X-Relay-Lease": lease, "Content-Type": "application/x-ndjson"})
    # AsyncClient logs the full URL (including the subject) at INFO. Use the
    # transport directly and never propagate upstream headers or error bodies.
    try:
        outgoing = httpx.Request(
            "POST", url, headers=headers, params=owner if lease else None,
            json=None if lease else {**owner, "waitMs": 25_000}, content=content,
            extensions={"timeout": httpx.Timeout(5, read=65 if lease else 30, write=30).as_dict()},
        )
        async with httpx.AsyncHTTPTransport() as transport:
            upstream = await transport.handle_async_request(outgoing)
            try:
                if upstream.status_code == 204:
                    return Response(status_code=204)
                if upstream.status_code == 200 and lease is None:
                    return Response(await upstream.aread(), media_type="application/json",
                                    headers={"Cache-Control": "no-store"})
                if upstream.status_code == 409:
                    return Response(status_code=409)
            finally:
                await upstream.aclose()
    except (httpx.HTTPError, ValueError):
        pass
    raise HTTPException(502, "Relay unavailable")


async def _disconnected(request: Request) -> None:
    # Claim has no client-controlled fields. Discard body events until the
    # ASGI server reports a disconnect, without buffering or polling.
    while (await request.receive())["type"] != "http.disconnect":
        pass


@router.post("/claim")
async def claim(request: Request, owner=Depends(_device_owner(False))) -> Response:
    poll = asyncio.create_task(_forward("claim", owner))
    disconnect = asyncio.create_task(_disconnected(request))
    try:
        done, _ = await asyncio.wait((poll, disconnect), return_when=asyncio.FIRST_COMPLETED)
        if poll in done:
            return poll.result()
        disconnect.result()
        return Response(status_code=204)
    finally:
        # Cancellation unwinds the per-poll transport and closes its socket.
        poll.cancel()
        disconnect.cancel()
        await asyncio.gather(poll, disconnect, return_exceptions=True)


async def _bounded_upload(request: Request) -> AsyncIterator[bytes]:
    total = 0
    async for block in request.stream():
        total += len(block)
        if total > MAX_UPLOAD:
            raise HTTPException(413, "Upload too large")
        if block:
            yield block


@router.post("/requests/{request_id}/response")
async def respond(request_id: str, request: Request, owner=Depends(_device_owner(True))) -> Response:
    leases = request.headers.getlist("x-relay-lease")
    if (len(leases) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{43}", leases[0])
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id)):
        raise HTTPException(400, "Invalid relay request")
    return await _forward(f"requests/{request_id}/response", owner,
                          lease=leases[0], content=_bounded_upload(request))
