"""Trusted side of Studio's cache-only integration protocol."""
import hashlib
import json
import time
import uuid

import integration_call_client as gateway
from integration_call_client import require
from integration_helpers import (
    CapabilityError, IntegrationMiss, bounded_json, canonical, helpers,
    integration_slugs, request_key,
)


class Pause(dict):
    """Only the trusted resolver constructs this control outcome."""


def validate_state(state, context, slugs):
    require(type(state) is dict and set(state) == {"binding", "cache", "receipts"})
    require(gateway.digest(state["binding"]))
    cache, receipts = state["cache"], state["receipts"]
    require(type(cache) is dict and type(receipts) is dict and cache.keys() == receipts.keys()
            and len(cache) <= 10)
    for key, value in cache.items():
        slug, tool, digest = key.split(":")
        require(request_key(dict(slug=slug, tool_id=tool, arguments={}), slugs)
                and gateway.digest(digest) and gateway.digest(receipts[key]))
        bounded_json(value, 262144)
    require(set(context["approved_receipt_ids"]) <= set(receipts.values()))


def pending_request(pending):
    return {"slug": pending["integration"]["slug"], "tool_id": pending["tool_id"],
            "arguments": pending["arguments"]}


def validate_pause(pending, state, context, slugs):
    validate_state(state, context, slugs)
    request = pending_request(pending)
    key = request_key(request, slugs)
    gateway.validate_pending(pending, request, context["job_id"])
    require(len(state["cache"]) < 10 and key not in state["cache"])
    return key


def local_pass(source, filename, intake, params, projection):
    # Only for the existing trusted local interpreter. No resolver in globals.
    ns = {"__name__": "leaf_local_tool", "__file__": filename}
    ns.update(helpers(projection["integration_caps"], projection["integration_cache"]))
    try:
        exec(compile(source, filename, "exec"), ns)
        return "ok", ns["run"](intake, params)
    except IntegrationMiss as miss:
        return "integration", miss.request


def run(tool, source, filename, intake, params, tenant_id, context, state, design, execute):
    caps = tool["capabilities"]
    slugs = integration_slugs(caps)
    gateway.validate_context(context)
    require(slugs and len(source.encode()) <= 1024 * 1024)
    org_id = str(uuid.UUID(tenant_id))
    require(len(canonical(intake)) <= 8 * 1024 * 1024 and len(canonical(params)) <= 262144)
    inputs = canonical([intake, params])
    binding = hashlib.sha256(canonical([
        org_id, context["subject_id"], context["job_id"], context["tier"],
        tool, source, inputs, design,
    ]).encode()).hexdigest()
    if state is None:
        state = {"binding": binding, "cache": {}, "receipts": {}}
    validate_state(state, context, slugs)
    require(state["binding"] == binding)
    cache = state["cache"]
    deadline = time.monotonic() + 120
    for _ in range(11):
        require(time.monotonic() < deadline)
        projection = {"integration_caps": ["integration.call:" + s for s in slugs],
                      "integration_cache": json.loads(canonical(cache))}
        kind, payload = execute(source, filename, *json.loads(inputs), projection=projection)
        require(time.monotonic() < deadline)
        if kind == "ok":
            return kind, payload
        require(kind == "integration" and type(payload) is dict)
        if set(payload) == {"integration_request"}:
            requests = [payload["integration_request"]]
        else:
            require(set(payload) == {"integration_requests"})
            requests = payload["integration_requests"]
        require(type(requests) is list and 1 <= len(requests) <= 10)
        batch = {request_key(r, slugs): r for r in requests}
        require(not batch.keys() & cache.keys() and len(batch) + len(cache) <= 10)
        if design and not all(gateway.read_allowed(org_id, r["slug"], r["tool_id"]) is True
                              for r in batch.values()):
            return "denied", "approval_required_in_test"
        for key, request in batch.items():
            require(time.monotonic() < deadline)
            outcome = gateway.validate_outcome(
                gateway.call_tool(org_id, context, request), request, context["job_id"])
            if outcome["status"] == "approval_required":
                if design:
                    return "denied", "approval_required_in_test"
                pending = {k: v for k, v in outcome.items() if k != "status"}
                return "pause", Pause(status="approval_required", pending_approval=pending,
                                      integration_state=state, ok=False)
            cache[key] = outcome["data"]
            state["receipts"][key] = outcome["receipt_id"]
    raise CapabilityError("integration call limit")
