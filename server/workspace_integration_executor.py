"""Tenant broker delegation and the only plugin runtime credential boundary."""
import asyncio
import hashlib
import json
import math
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from workspace_integrations_flag import is_staging

MAX_BODY = 64 * 1024
MAX_RESULT = 256 * 1024
# Mirror StaticRouter.FORBIDDEN_SERVICES. A single such service invalidates discovery.
RESERVED = frozenset({"cadwalk-elevate", "vm-ssh", "browser-session", "desktop-control", "mcp-portal"})
ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
PRINCIPAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}")
APPROVAL = re.compile(r"[A-Za-z0-9_-]{16,256}")
DIGEST = re.compile(r"[0-9a-f]{64}")
STATUS = {
    "unauthorized": 401, "replay": 403, "binding_mismatch": 403,
    "approval_required": 403, "unknown_integration": 404,
    "integration_not_connected": 404, "unknown_tool": 404,
    "invalid_arguments": 422, "upstream_unavailable": 502,
    "upstream_error": 502, "response_too_large": 502,
    "upstream_credential_reflected": 502, "egress_refused": 502,
    "credential_unavailable": 502,
}


class IntegrationError(Exception):
    def __init__(self, code):
        self.code = code if type(code) is str and code in STATUS else "upstream_error"
        super().__init__(self.code)


def require(condition, code="invalid_arguments"):
    if not condition:
        raise IntegrationError(code) from None


def _validate_json(value, depth=0):
    require(depth <= 32)
    if isinstance(value, dict):
        for key, item in value.items():
            require(isinstance(key, str))
            key.encode()
            _validate_json(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _validate_json(item, depth + 1)
    elif isinstance(value, str):
        value.encode()
    else:
        require(value is None or type(value) in (int, bool)
                or (type(value) is float and math.isfinite(value)))


def canonical_json(value):
    _validate_json(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def argument_digest(value):
    return hashlib.sha256(canonical_json(value)).hexdigest()


def parse_json(raw):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs))
        return obj

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
        _validate_json(value)
        require(isinstance(value, dict))
        return value
    except Exception:
        raise IntegrationError("invalid_arguments") from None


async def read_body(request):
    async def collect():
        data = bytearray()
        for size in request.headers.getlist("content-length"):
            require(size.isascii() and size.isdigit() and int(size) <= MAX_BODY)
        async for chunk in request.stream():
            require(len(data) + len(chunk) <= MAX_BODY)
            data.extend(chunk)
        return parse_json(data)

    try:
        return await asyncio.wait_for(collect(), 5)
    except Exception:
        raise IntegrationError("invalid_arguments") from None


def validate_slug(value):
    require(isinstance(value, str) and len(value) <= 44 and ID.fullmatch(value))
    return value


def validate_tool_id(value):
    require(isinstance(value, str) and len(value) <= 64 and ID.fullmatch(value)
            and value != "catalog")
    return value


def service_slug(value):
    require(isinstance(value, str) and value.startswith("int-"))
    return validate_slug(value[4:])


def _connection():
    import platform_link
    platform_link._ensure_platform_package()
    from leaf_platform import db
    return db.connection()


def results_store():
    import platform_link
    platform_link._ensure_platform_package()
    from leaf_platform import workspace_integration_results_store
    return workspace_integration_results_store


def plugin_subject(subject):
    # Hash the full identity because replacement and truncation can collide.
    return "s:" + hashlib.sha256(subject.encode()).hexdigest()


def plugin_receipt(org, service, tool, digest, identifier):
    return argument_digest(dict(tenant_id=org, service_id=service, tool_id=tool,
                                argument_digest=digest, call_id=identifier))


def _store():
    from leaf_platform import workspace_integrations_store
    return workspace_integrations_store


def _providers():
    import integration_providers
    return integration_providers


def consume_jti(conn, jti, expires_at):
    return _store().consume_jti(conn, jti, expires_at)


def open_credential(conn, org_id, integration_id, kms=None):
    return _store().open_credential(conn, org_id, integration_id, kms=kms)


@contextmanager
def chat_metadata_connection():
    import platform_link
    platform_link._ensure_platform_package()
    from leaf_platform import db
    with db.get_pool().connection(timeout=2) as conn:
        conn.execute("SET LOCAL statement_timeout = '2000ms'")
        yield conn


def connected_rows(org_id, *, connect=None):
    with (connect or _connection)() as conn:
        rows = _store().list_integrations(conn, org_id)
    return [row for row in rows if str(row["org_id"]) == org_id and row["state"] == "connected"
            and row["slug"] not in RESERVED]


def resolve_integration(org_id, slug, *, connect=None):
    for item in connected_rows(org_id, connect=connect):
        if item["slug"] == slug:
            with (connect or _connection)() as conn:
                store = _store()
                try:
                    row = store.get_integration(conn, org_id, item["id"])
                except store.Missing:
                    raise IntegrationError("unknown_integration") from None
            require(str(row["org_id"]) == org_id and row["slug"] == slug
                    and row["id"] == item["id"], "binding_mismatch")
            require(row["state"] == "connected", "integration_not_connected")
            return row
    raise IntegrationError("unknown_integration")


def _config(row):
    require(type(row["require_approval_for_reads"]) is bool, "unknown_tool")
    return dict(row["config_json"], require_approval_for_reads=row["require_approval_for_reads"])


def _tools(row):
    return _providers().provider(row["kind"]).build_tools(_config(row))


def resolve_tool(row, tool_id):
    matches = [t for t in _tools(row) if t["tool_id"] == validate_tool_id(tool_id)]
    require(len(matches) == 1 and matches[0]["effect"] in
            ("read", "external_read", "external_write"), "unknown_tool")
    return matches[0]


_STAGING_BROKER = "https://staging-api.leafdesign.ai"
_STAGING_DEFAULTS = {
    "LEAF_TENANT_MCP_BROKER_URL": _STAGING_BROKER,
    "LEAF_INTEGRATION_BROKER_ISSUER": _STAGING_BROKER,
    "LEAF_INTEGRATION_BROKER_JWKS_URL": _STAGING_BROKER + "/mcp/.well-known/delegation-jwks.json",
}


def _broker_setting(name):
    if name not in os.environ and is_staging():
        return _STAGING_DEFAULTS[name]
    return os.environ[name]


def https_url(name, *, origin=False):
    url = _broker_setting(name)
    parsed = urlsplit(url)
    require(parsed.scheme == "https" and parsed.hostname and parsed.username is None
            and not parsed.query and not parsed.fragment and "\\" not in url
            and (not origin or parsed.path in ("", "/")), "upstream_unavailable")
    return url.rstrip("/")


async def exchange(method, url, headers, body, limit, timeout):
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=timeout) as client:
        async with client.stream(method, url, headers={**headers, "Accept-Encoding": "identity"},
                                 content=body) as response:
            require(response.headers.get("content-encoding", "identity") == "identity"
                    and not 300 <= response.status_code < 400, "upstream_error")
            data = bytearray()
            async for chunk in response.aiter_raw():
                require(len(data) + len(chunk) <= limit, "response_too_large")
                data.extend(chunk)
            return response.status_code, parse_json(data)


_key_lock = threading.Lock()
_cache = (None, 0, {})


async def _fetch_jwks(url):
    import jwt

    status, doc = await asyncio.wait_for(exchange("GET", url, {}, None, MAX_BODY, 5), 5)
    require(status == 200 and isinstance(doc["keys"], list) and 1 <= len(doc["keys"]) <= 16)
    keys = {}
    for item in doc["keys"]:
        kid = item["kid"]
        require(isinstance(kid, str) and 0 < len(kid) <= 256 and kid not in keys
                and item["kty"] == "RSA" and item.get("alg", "RS256") == "RS256"
                and item.get("use", "sig") == "sig" and "d" not in item)
        key = jwt.algorithms.RSAAlgorithm.from_jwk(item)
        require(2048 <= key.key_size <= 4096)
        keys[kid] = key
    return keys


def _verification_key(kid):
    global _cache
    url = https_url("LEAF_INTEGRATION_BROKER_JWKS_URL")
    before = _cache
    require(_key_lock.acquire(timeout=6), "unauthorized")
    try:
        source, until, keys = _cache
        if source != url or until <= time.monotonic() or (kid not in keys and before is _cache):
            keys = asyncio.run(_fetch_jwks(url))
            _cache = (url, time.monotonic() + 300, keys)
        return keys[kid]
    finally:
        _key_lock.release()


def verify_delegation(bearer):
    try:
        import jwt

        require(len(bearer) <= 8192 and re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", bearer, re.ASCII))
        header, payload, _ = bearer.split(".")
        header = parse_json(jwt.utils.base64url_decode(header))
        parse_json(jwt.utils.base64url_decode(payload))
        kid = header["kid"]
        require(header["alg"] == "RS256" and isinstance(kid, str) and 0 < len(kid) <= 256
                and "crit" not in header and "b64" not in header)
        issuer = _broker_setting("LEAF_INTEGRATION_BROKER_ISSUER")
        require(issuer)
        claims = jwt.decode(
            bearer, _verification_key(kid), algorithms=["RS256"], issuer=issuer,
            audience="urn:leaf:tenant-mcp-downstream",
            options={"strict_aud": True, "require": [
                "iat", "nbf", "exp", "jti", "principal_binding", "service_id", "tool_id",
                "effect", "argument_digest", "approval_id",
            ]},
        )
        require(claims["iss"] == issuer and all(type(claims[k]) is int for k in ("iat", "nbf", "exp"))
                and 0 < claims["exp"] - claims["iat"] <= 60)
        binding = claims["principal_binding"]
        require(isinstance(binding, list) and len(binding) == 6
                and all(PRINCIPAL.fullmatch(x) for x in binding)
                and str(UUID(binding[0])) == binding[0]
                and binding[5] in ("plugin", "author", "spine"))
        require(PRINCIPAL.fullmatch(claims["jti"]) and DIGEST.fullmatch(claims["argument_digest"])
                and all(isinstance(claims[k], str) for k in
                        ("approval_id", "service_id", "tool_id", "effect")))
    except Exception:
        raise IntegrationError("unauthorized") from None
    with _connection() as conn:
        require(consume_jti(conn, claims["jti"], claims["exp"]), "replay")
    return claims


def _verify_binding(claims, service, tool, effect, args):
    require(claims["service_id"] == service and claims["tool_id"] == tool
            and claims["effect"] == effect
            and secrets.compare_digest(claims["argument_digest"], argument_digest(args)),
            "binding_mismatch")
    if effect == "read":
        require(claims["approval_id"] == "", "binding_mismatch")
    else:
        require(APPROVAL.fullmatch(claims["approval_id"]), "approval_required")


def catalog(claims, body):
    _verify_binding(claims, "int-catalog", "catalog", "read", body)
    require(set(body) == {"service_ids"} and isinstance(body["service_ids"], list)
            and 1 <= len(body["service_ids"]) <= 25)
    slugs = {service_slug(s) for s in body["service_ids"]}
    tools = []
    total = len(b'{"tools":[]}')
    for row in connected_rows(claims["principal_binding"][0]):
        if row["slug"] not in slugs:
            continue
        try:
            definitions = _tools(row)
        except Exception:
            continue
        for tool in definitions:
            try:
                schema = tool["input_schema"]
                require(isinstance(schema, dict) and schema.get("type") == "object"
                        and len(canonical_json(schema)) <= 2048
                        and isinstance(tool["description"], str)
                        and tool["effect"] in ("read", "external_read", "external_write"))
                entry = dict(service_id="int-" + row["slug"], tool_id=validate_tool_id(tool["tool_id"]),
                             description=tool["description"][:400], input_schema=schema, effect=tool["effect"])
                size = len(canonical_json(entry))
            except Exception:
                continue
            total += size + bool(tools)
            require(total <= MAX_RESULT, "response_too_large")
            tools.append(entry)
    return {"tools": tools}


def _exchange_refresh(endpoint, form):
    providers = _providers()
    budget = providers.Budget()
    with providers.request("POST", endpoint, budget, data=form) as response:
        require(response.status_code == 200, "credential_unavailable")
        return providers.decode(providers.read(response, budget))


def _refresh_oauth_if_needed(row, secret):
    expiry = secret.get("expires_at")
    if expiry is None or expiry > time.time() + 30:
        return secret
    providers = _providers()
    require(secret.get("resource") == row["config_json"]["url"]
            and secret.get("refresh_token"), "credential_unavailable")
    form = dict(grant_type="refresh_token", refresh_token=secret["refresh_token"],
                resource=secret["resource"], client_id=secret["client_id"])
    if secret.get("client_secret"):
        form["client_secret"] = secret["client_secret"]
    token = {}
    refreshed = {}
    try:
        from routers.tenant_mcp import _check_audience
        token = providers.bounded(_exchange_refresh)(secret["token_endpoint"], form)
        require(isinstance(token, dict) and token.get("token_type", "Bearer").lower() == "bearer",
                "credential_unavailable")
        _check_audience(token, secret["resource"])
        refreshed.update(secret, access_token=token["access_token"],
                         refresh_token=token.get("refresh_token", secret["refresh_token"]))
        for name in ("access_token", "refresh_token"):
            require(re.fullmatch(r"[!-~]{1,8192}", refreshed[name]), "credential_unavailable")
        refreshed.pop("expires_at", None)
        if "expires_in" in token:
            seconds = token["expires_in"]
            require(type(seconds) in (int, float) and 0 < seconds <= 31536000, "credential_unavailable")
            refreshed["expires_at"] = time.time() + seconds
        providers.protect([row["config_json"], row["label"]], refreshed)
        with _connection() as conn:
            _store().rotate_credential(conn, row["org_id"], row["id"], refreshed,
                                       expected=row["updated_at"])
        return refreshed
    except Exception:
        refreshed.clear()
        raise IntegrationError("credential_unavailable") from None
    finally:
        form.clear()
        if isinstance(token, dict):
            token.clear()


def _clear(secret):
    if isinstance(secret, bytearray):
        secret[:] = b"\0" * len(secret)
    elif isinstance(secret, dict):
        for item in secret.values():
            _clear(item)
        secret.clear()


def _invoke(row, tool, args):
    secret = current = None
    providers = _providers()
    try:
        # Bind the credential read to the same connected configuration we checked.
        with _connection() as conn, conn.transaction():
            locked = conn.execute(
                "SELECT id FROM workspace_integrations WHERE org_id=%s AND id=%s "
                "AND updated_at=%s AND state='connected' FOR SHARE",
                (row["org_id"], row["id"], row["updated_at"]),
            ).fetchone()
            require(locked, "integration_not_connected")
            secret = open_credential(conn, row["org_id"], row["id"])
        current = secret
        if row["auth_type"] == "oauth2":
            current = _refresh_oauth_if_needed(row, secret)
        try:
            data = providers.provider(row["kind"]).execute(_config(row), current, tool, args)
            providers.protect(data, secret)
            if current is not secret:
                providers.protect(data, current)
            result = {"ok": True, "data": data}
            require(len(canonical_json(result)) <= MAX_RESULT, "response_too_large")
            return result
        except providers.Failure as error:
            raise IntegrationError(error.code) from None
        except IntegrationError as error:
            raise IntegrationError(error.code) from None
        except Exception:
            raise IntegrationError("upstream_error") from None
    except IntegrationError:
        raise
    except Exception:
        raise IntegrationError("credential_unavailable") from None
    finally:
        _clear(secret)
        _clear(current)


def execute(claims, body):
    require(set(body) == {"service_id", "tool_id", "arguments"} and isinstance(body["arguments"], dict))
    service, tool, args = body["service_id"], body["tool_id"], body["arguments"]
    require(service == claims["service_id"] and tool == claims["tool_id"], "binding_mismatch")
    row = resolve_integration(claims["principal_binding"][0], service_slug(service))
    effect = resolve_tool(row, tool)["effect"]
    _verify_binding(claims, service, tool, effect, args)
    result = _invoke(row, tool, args)
    try:
        with _connection() as conn, conn.transaction():
            conn.execute("UPDATE workspace_integrations SET last_used_at=now() WHERE org_id=%s AND id=%s",
                         (row["org_id"], row["id"]))
    except Exception:
        pass
    return result
