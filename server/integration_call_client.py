"""Trusted platform transport. No integration credentials live in this process."""
import asyncio
from contextlib import contextmanager
import json
import os
import re
import time
import uuid
from datetime import datetime
from urllib.parse import urlsplit

import httpx

from integration_helpers import bounded_json, canonical, request_key
from workspace_integrations_flag import workspace_integrations_enabled


class IntegrationError(Exception):
    pass


def require(condition):
    if not condition:
        raise IntegrationError("integration refused") from None


def digest(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value)


def validate_context(ctx):
    require(type(ctx) is dict and set(ctx) == {
        "subject_id", "tier", "job_id", "approved_receipt_ids"})
    for key, limit in (("subject_id", 256), ("job_id", 128), ("tier", 64)):
        value = ctx[key]
        require(type(value) is str and 1 <= len(value) <= limit
                and all(33 <= ord(c) <= 126 for c in value))
    receipts = ctx["approved_receipt_ids"]
    require(type(receipts) is list and len(receipts) <= 10
            and all(digest(r) for r in receipts) and len(set(receipts)) == len(receipts))


def expiry(value):
    if type(value) is str:
        require(len(value) <= 40)
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        require(stamp.tzinfo is not None)
        return stamp.timestamp()
    require(type(value) in (int, float) and 0 < value < 1e11)
    return value


def validate_pending(pending, request, job_id):
    require(type(pending) is dict and set(pending) == {
        "approval_id", "argument_digest", "expires_at", "integration",
        "tool_id", "effect", "arguments", "job_id"} and pending["job_id"] == job_id)
    integration = pending["integration"]
    require(type(integration) is dict and set(integration) == {"slug", "label"}
            and integration["slug"] == request["slug"]
            and type(integration["label"]) is str and 1 <= len(integration["label"]) <= 80
            and integration["label"].isprintable()
            and pending["tool_id"] == request["tool_id"]
            and pending["effect"] in ("external_read", "external_write")
            and canonical(pending["arguments"]) == canonical(request["arguments"])
            and digest(pending["argument_digest"])
            and type(pending["approval_id"]) is str
            and re.fullmatch(r"[a-zA-Z0-9_-]{16,256}", pending["approval_id"])
            and time.time() < expiry(pending["expires_at"]) <= time.time() + 86400)


def validate_outcome(value, request, job_id):
    require(type(value) is dict)
    if value.get("status") == "completed":
        require(set(value) == {"status", "receipt_id", "data"} and digest(value["receipt_id"]))
        bounded_json(value["data"], 262144)
    else:
        require(value.get("status") == "approval_required")
        validate_pending({k: v for k, v in value.items() if k != "status"}, request, job_id)
    return value


def strict_pairs(items):
    result = dict(items)
    require(len(result) == len(items))
    return result


async def _post(org_id, context, request):
    require(workspace_integrations_enabled())
    origin = os.environ.get("LEAF_PLATFORM_BASE_URL", "").rstrip("/")
    url = urlsplit(origin)
    secret = os.environ.get("LEAF_APP_DISPATCH_SECRET", "").strip()
    require(url.scheme == "https" and url.hostname and url.username is None and url.password is None
            and not url.path and not url.query and not url.fragment and secret.strip())
    headers = {"X-Dispatch-Secret": secret, "X-Tenant-Id": str(uuid.UUID(org_id)),
               "X-Subject-Id": context["subject_id"], "Content-Type": "application/json",
               "Accept-Encoding": "identity"}
    raw = bytearray()
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                 timeout=httpx.Timeout(15, connect=3)) as client:
        async with client.stream("POST", origin + "/internal/integrations/tool-call",
                                 content=canonical(dict(request, job_id=context["job_id"])),
                                 headers=headers) as response:
            require(response.status_code in (200, 202)
                    and response.headers.get("content-encoding", "identity") == "identity")
            async for chunk in response.aiter_raw():
                require(len(raw) + len(chunk) <= 262144 + 1024)
                raw.extend(chunk)
            require(secret not in raw.decode() and len(raw) <= 262144)
            value = json.loads(raw.decode(), object_pairs_hook=strict_pairs)
            require(secret not in canonical(value))
            require(value["status"] == ("completed" if response.status_code == 200
                                        else "approval_required"))
            return validate_outcome(value, request, context["job_id"])


def call_tool(org_id, context, request):
    require(workspace_integrations_enabled())
    try:
        validate_context(context)
        request_key(request, [request["slug"]])
        return asyncio.run(asyncio.wait_for(_post(org_id, context, request), timeout=18))
    except Exception:
        pass
    raise IntegrationError("integration unavailable") from None


def read_allowed(org_id, slug, tool_id):
    if not workspace_integrations_enabled():
        return False
    try:
        from workspace_integration_executor import resolve_integration, resolve_tool
        row = resolve_integration(org_id, slug)
        return resolve_tool(row, tool_id)["effect"] == "read"
    except Exception:
        return False


@contextmanager
def approved_result(pending, *, org_id, subject_id, job_id):
    """Commit consumption only after the paused job accepts the result."""
    require(workspace_integrations_enabled())
    import workspace_integration_executor as ex
    approval = pending["approval_id"]
    with ex._connection() as conn:
        result = ex.results_store().take_result(
            conn, org_id, ex.plugin_subject(subject_id), job_id, approval)
        if result is not None:
            validate_outcome(result, {}, job_id)
            require(result["receipt_id"] == ex.plugin_receipt(
                org_id, "int-" + pending["integration"]["slug"], pending["tool_id"],
                pending["argument_digest"], approval))
        yield result
