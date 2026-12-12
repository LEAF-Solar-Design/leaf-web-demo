"""Member plugin calls and human approval through the tenant MCP broker."""
import asyncio
from dataclasses import dataclass
import secrets
import time
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.routing import APIRoute
import httpx
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

import deps
import mcp_authority
import workspace_integration_executor as ex
from routers import mcp_gateway
from routers.workspace_integrations import IntegrationsDisabled, require_integrations

_ERRORS = {
    401: "unauthenticated", 403: "forbidden", 404: "unknown_integration",
    409: "approval_consumed", 422: "invalid_arguments", 429: "rate_limited",
    502: "upstream_unavailable", 504: "timeout",
}


class _Failure(Exception):
    def __init__(self, status):
        self.status = status
        super().__init__(_ERRORS[status])


class _PrivateRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def call(request):
            try:
                response = await handler(request)
                response.headers["Cache-Control"] = "no-store"
                return response
            except IntegrationsDisabled:
                raise
            except HTTPException as error:
                status = error.status_code if error.status_code in (401, 403) else 502
            except _Failure as error:
                status = error.status
            except ex.IntegrationError as error:
                status = ex.STATUS[error.code]
            except (asyncio.TimeoutError, httpx.TimeoutException):
                status = 504
            except Exception:
                status = 502
            return JSONResponse({"detail": _ERRORS[status]}, status, headers={"Cache-Control": "no-store"})

        return call


router = APIRouter(route_class=_PrivateRoute, dependencies=[Depends(require_integrations)])


@dataclass(frozen=True)
class Member:
    org: str
    subject: str
    tier: str


def _member(org, subject):
    if not subject or len(subject) > 1024 or subject.startswith("leaf-investor-demo|"):
        raise _Failure(403)
    active, tier = deps.resolve_active_platform_tenant_authority(subject)
    if org != active or str(UUID(active)) != active or tier == "guest":
        raise _Failure(403)
    if _role(org, subject) not in ("owner", "editor", "read_only", "reviewer"):
        raise _Failure(403)
    return Member(org, ex.plugin_subject(subject), tier)


def _role(org, subject):
    from routers.workspace_integrations import _role as role
    return role(org, subject)


def _require_plugin_member(tenant=Depends(deps.require_tenant)):
    if (not deps.auth_live() or not isinstance(tenant, deps.TenantContext)
            or not tenant.authority_resolved or tenant.verified_demo or tenant.backedge
            or not tenant.subject or tenant.tier == "guest" or tenant.org_id != str(tenant)):
        raise _Failure(401)
    return _member(str(tenant), tenant.subject)


def _header(request, key):
    values = request.headers.getlist(key)
    if len(values) > 1:
        raise _Failure(422)
    return values[0] if values else None


def _require_dispatch_member(request: Request):
    if not deps._dispatch_secret_ok(_header(request, "x-dispatch-secret")):
        raise _Failure(401)
    return _member(_header(request, "x-tenant-id"), _header(request, "x-subject-id"))


def _plugin_identity(member):
    return dict(session_id="plugin:" + member.subject, authority_turn_id="plugin",
                subscription_mount_id="plugin", runner_profile_id="plugin")


def _mint_plugin_attachment(member, service, effect):
    plan, effects = mcp_authority.plugin_tier_authority(member.tier)
    if effect not in effects:
        raise _Failure(403)
    connected = tuple("int-" + ex.validate_slug(row["slug"]) for row in ex.connected_rows(member.org))
    if service not in connected:
        raise _Failure(404)
    return mcp_gateway._sign_attachment(
        tenant_id=member.org, subject_id=member.subject, identity=_plugin_identity(member),
        direction="plugin", plan=plan, effects=effects,
        services=mcp_authority.PUBLIC_SERVICES + connected,
    )


def _validate_job(job):
    ex.require(isinstance(job, str) and 1 <= len(job) <= 128
               and all(33 <= ord(c) <= 126 for c in job))


def _reserve_job_call(member, job):
    prefix = "job:" + ex.argument_digest([member.org, member.subject, job])
    with ex._connection() as conn:
        for slot in range(10):
            if ex.consume_jti(conn, f"{prefix}:{slot}", int(time.time()) + 86400):
                return
    raise _Failure(429)


def _broker_error(status, code):
    if code in ("approval_decided", "approval_consumed"):
        raise _Failure(409)
    if status == 429 or code in ("rate_limited", "rate_limit_exceeded"):
        raise _Failure(429)
    if code in ("unknown_tool", "unknown_integration", "integration_not_connected", "unknown_approval"):
        raise _Failure(404)
    if code in ("invalid_arguments", "invalid_approval_id", "invalid_argument_digest"):
        raise _Failure(422)
    if status in (401, 403) or code in (
        "approval_identity_mismatch", "approval_actor_mismatch", "approval_digest_mismatch",
        "expired_approval", "policy_denied", "forbidden",
    ):
        raise _Failure(403)
    if status == 504:
        raise _Failure(504)
    raise _Failure(502)


def _check(condition):
    if not condition:
        raise _Failure(502)


async def _broker_http(method, path, token, body=None, channel=None):
    require_integrations()
    url = ex.https_url("LEAF_TENANT_MCP_BROKER_URL", origin=True) + "/mcp" + path
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    if channel:
        headers["X-Leaf-Gateway-Channel"] = channel
    try:
        status, result = await ex.exchange(
            method, url, headers, ex.canonical_json(body) if body is not None else None,
            2 * ex.MAX_RESULT + ex.MAX_BODY, 20,
        )
        # MCP may include a text copy alongside structuredContent. Never forward it.
        raw = ex.canonical_json(result)
        _check(token.encode() not in raw and (not channel or channel.encode() not in raw))
    except ex.IntegrationError:
        raise _Failure(502) from None
    if status != 200 or result.get("status") == "error":
        _broker_error(status, result.get("code"))
    return result


async def _broker_rpc(attachment, name, args):
    call_id = secrets.token_hex(16)
    request = {"jsonrpc": "2.0", "id": call_id, "method": "tools/call",
               "params": {"name": name, "arguments": args}}
    reply = await _broker_http("POST", "", attachment["bearer_token"], request,
                               attachment["channel_secret"])
    _check(reply.get("jsonrpc") == "2.0" and reply.get("id") == call_id and "error" not in reply)
    result = reply["result"]
    _check(result.get("isError", False) is False)
    data = result["structuredContent"]
    if data.get("status") not in ("completed", "approval_required"):
        _broker_error(200, data.get("code"))
    return data, call_id


def _approval_digest(member, call, effect):
    identity = _plugin_identity(member)
    binding = [member.org, member.subject, identity["session_id"], identity["authority_turn_id"],
               identity["subscription_mount_id"], identity["runner_profile_id"]]
    return ex.argument_digest(dict(call, identity=binding, effect=effect))


def _completed(member, call, digest, identifier, result):
    _check(result["status"] == "completed")
    receipt = ex.plugin_receipt(member.org, call["service_id"], call["tool_id"], digest, identifier)
    payload = dict(status="completed", data=result["result"], receipt_id=receipt)
    _check(len(ex.canonical_json(payload)) <= ex.MAX_RESULT)
    return payload


def _with_store(operation, member, *args):
    with ex._connection() as conn:
        return operation(conn, member.org, member.subject, *args)


def _resolve(member, call):
    row = ex.resolve_integration(member.org, ex.service_slug(call["service_id"]))
    effect = ex.resolve_tool(row, call["tool_id"])["effect"]
    if effect not in mcp_authority.plugin_tier_authority(member.tier)[1]:
        raise _Failure(403)
    return row, effect


async def _tool_call(member, body):
    require_integrations()
    if "job_id" in body:
        _validate_job(body["job_id"])
    job = body.pop("job_id", None)
    ex.require(body.keys() <= {"slug", "tool_id", "arguments"})
    slug = ex.validate_slug(body.get("slug"))
    call = dict(service_id="int-" + slug, tool_id=ex.validate_tool_id(body.get("tool_id")),
                arguments=body.get("arguments", {}))
    ex.require(isinstance(call["arguments"], dict) and len(ex.canonical_json(call["arguments"])) <= ex.MAX_BODY)
    if job is not None:
        await run_in_threadpool(_reserve_job_call, member, job)
    row, effect = await run_in_threadpool(_resolve, member, call)
    attachment = await run_in_threadpool(_mint_plugin_attachment, member, call["service_id"], effect)
    name = "services_read" if effect == "read" else "services_request"
    result, call_id = await _broker_rpc(attachment, name, call)
    if effect == "read":
        return JSONResponse(_completed(member, call, ex.argument_digest(call["arguments"]), call_id, result))
    digest = _approval_digest(member, call, effect)
    _check(result["status"] == "approval_required" and ex.APPROVAL.fullmatch(result["approval_id"])
           and secrets.compare_digest(digest, result["argument_digest"])
           and type(result["expires_at"]) is int and result["expires_at"] > time.time())
    if job is not None:
        await run_in_threadpool(_with_store, ex.results_store().bind_job, member, job,
                                result["approval_id"], result["expires_at"])
    return JSONResponse(dict(status="approval_required", approval_id=result["approval_id"],
                             **({"job_id": job} if job is not None else {}),
                             argument_digest=digest, expires_at=result["expires_at"],
                             integration={"slug": slug, "label": row["label"]}, effect=effect,
                             tool_id=call["tool_id"], arguments=call["arguments"]), 202)


async def _approve_tool_call(member, body):
    require_integrations()
    ex.require(set(body) - {"job_id"} == {"approval_id", "argument_digest"})
    if "job_id" in body:
        _validate_job(body["job_id"])
    aid, digest = body["approval_id"], body["argument_digest"]
    ex.require(isinstance(aid, str) and ex.APPROVAL.fullmatch(aid)
               and isinstance(digest, str) and ex.DIGEST.fullmatch(digest))
    token, _ = await run_in_threadpool(
        mcp_gateway._mint_human_approval_token, tenant_id=member.org, subject_id=member.subject,
        identity=_plugin_identity(member), approval_id=aid, argument_digest=digest,
    )
    path = "/approvals/" + aid
    review = await _broker_http("GET", path, token)
    _check(review["approval_id"] == aid and type(review["expires_at"]) is int
           and review["expires_at"] > time.time() and isinstance(review["arguments"], dict)
           and len(ex.canonical_json(review["arguments"])) <= ex.MAX_BODY)
    call = {k: review[k] for k in ("service_id", "tool_id", "arguments")}
    _, effect = await run_in_threadpool(_resolve, member, call)
    if (effect == "read" or not secrets.compare_digest(review["argument_digest"], digest)
            or not secrets.compare_digest(_approval_digest(member, call, effect), digest)):
        raise _Failure(403)
    store = ex.results_store()
    job = await run_in_threadpool(_with_store, store.approval_job, member, aid)
    for source in (review, body):
        if "job_id" in source:
            _validate_job(source["job_id"])
            if job is not None and source["job_id"] != job:
                raise _Failure(403)
            job = source["job_id"]
    approved = await _broker_http("POST", path, token, {"argument_digest": digest})
    _check(approved.get("status") == "approved")
    attachment = await run_in_threadpool(_mint_plugin_attachment, member, call["service_id"], effect)
    result, _ = await _broker_rpc(attachment, "services_confirm", {"approval_id": aid})
    payload = _completed(member, call, digest, aid, result)
    if job is not None:
        await run_in_threadpool(_with_store, store.put_result, member, job, aid,
                                payload["data"], payload["receipt_id"])
    return JSONResponse(payload)


@router.post("/api/integrations/tool-call")
async def plugin_call(request: Request, member=Depends(_require_plugin_member)):
    return await asyncio.wait_for(_tool_call(member, await ex.read_body(request)), 20)


@router.post("/internal/integrations/tool-call")
async def dispatch_call(request: Request, member=Depends(_require_dispatch_member)):
    return await asyncio.wait_for(_tool_call(member, await ex.read_body(request)), 20)


@router.post("/api/integrations/tool-call/approve")
async def plugin_approve(request: Request, member=Depends(_require_plugin_member)):
    return await asyncio.wait_for(_approve_tool_call(member, await ex.read_body(request)), 20)
