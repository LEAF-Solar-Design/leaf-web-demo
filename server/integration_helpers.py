"""Pure cache projection. Also embedded verbatim in the isolated Python runner."""
import hashlib
import json
import math
import re


class CapabilityError(Exception):
    pass


class IntegrationMiss(BaseException):
    def __init__(self, request):
        self.request = request


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def bounded_json(value, limit, depth=0):
    if depth > 40 or type(value) not in (dict, list, str, int, float, bool, type(None)):
        raise CapabilityError("invalid integration JSON")
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise CapabilityError("invalid integration JSON")
            key.encode()
            bounded_json(item, limit, depth + 1)
    elif type(value) is list:
        for item in value:
            bounded_json(item, limit, depth + 1)
    elif type(value) is str:
        value.encode()
    if type(value) is float and not math.isfinite(value):
        raise CapabilityError("invalid integration JSON")
    if not depth and len(canonical(value)) > limit:
        raise CapabilityError("integration size exceeded")


def identifier(value, size):
    return (type(value) is str and 1 <= len(value) <= size
            and re.fullmatch("[a-z0-9]+(?:-[a-z0-9]+)*", value))


def integration_slugs(caps):
    if type(caps) not in (list, tuple) or any(type(c) is not str for c in caps):
        raise CapabilityError("invalid capabilities")
    slugs = [c.removeprefix("integration.call:") for c in caps if c.startswith("integration.")]
    if (slugs and len(caps) != len(set(caps))) or len(slugs) > 6 or len(set(slugs)) != len(slugs) or any(not identifier(s, 44) for s in slugs):
        raise CapabilityError("invalid integration capability")
    return slugs


def request_key(request, slugs):
    if type(request) is not dict or set(request) != {"slug", "tool_id", "arguments"}:
        raise CapabilityError("invalid integration request")
    slug, tool, args = request["slug"], request["tool_id"], request["arguments"]
    if (not identifier(slug, 44) or slug not in slugs or not identifier(tool, 64)
            or tool == "catalog" or type(args) is not dict):
        raise CapabilityError("integration denied")
    bounded_json(args, 65536)
    return slug + ":" + tool + ":" + hashlib.sha256(canonical(args).encode()).hexdigest()


def helpers(caps, cache):
    slugs = integration_slugs(caps)
    if not slugs:
        return {}
    count = 0

    def resolve(calls, single=False):
        nonlocal count
        if type(calls) is not list or not 1 <= len(calls) <= 10 - count:
            raise CapabilityError("integration call limit")
        count += len(calls)
        missing, results = [], []
        for entry in calls:
            if type(entry) not in (tuple, list) or len(entry) != 3:
                raise CapabilityError("invalid integration request")
            slug, tool_id, args = entry
            request = dict(slug=slug, tool_id=tool_id, arguments={} if args is None else args)
            key = request_key(request, slugs)
            if key in cache:
                results.append(json.loads(canonical(cache[key])))
            else:
                missing.append(request)
        if missing:
            raise IntegrationMiss({"integration_request": missing[0]} if single
                                  else {"integration_requests": missing})
        return results

    def call_integration(slug, tool_id, arguments=None):
        return resolve([(slug, tool_id, arguments)], True)[0]

    return {"call_integration": call_integration, "call_integrations": lambda calls: resolve(calls)}
