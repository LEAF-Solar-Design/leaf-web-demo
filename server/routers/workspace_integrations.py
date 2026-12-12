"""Member catalog and owner-only lifecycle for Studio workspace integrations."""
import asyncio
import json
import os
import re
import time
from contextlib import contextmanager
from urllib.parse import quote_plus, urlsplit
from uuid import UUID, uuid4

import requests
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.datastructures import QueryParams

import deps
from workspace_integrations_flag import workspace_integrations_enabled
import integration_providers as providers
import platform_link
from integration_providers import Failure, require
from routers import tenant_mcp


def _store():
    platform_link._ensure_platform_package()
    from leaf_platform import workspace_integrations_store
    return workspace_integrations_store


@contextmanager
def _connection():
    platform_link._ensure_platform_package()
    from leaf_platform import db
    with db.connection() as conn:
        yield conn


def _error(exc):
    status, code = 503, "credential_unavailable"
    if isinstance(exc, HTTPException):
        status = exc.status_code
        code = {400: "tls_required", 401: "unauthorized", 403: "forbidden",
                404: "unknown_integration", 422: "invalid_arguments"}.get(status, "unavailable")
    elif isinstance(exc, Failure):
        code = exc.code
        status = 422 if code in ("invalid_arguments", "egress_refused") else 502
    elif isinstance(exc, tenant_mcp.McpConnectError):
        status, code = 502, "upstream_error"
    else:
        try:
            vault = _store()
            if isinstance(exc, vault.VaultError):
                code = exc.code
                status = {vault.CapacityError: 429, vault.Conflict: 409, vault.Invalid: 422,
                          vault.Missing: 404}.get(type(exc), 503)
        except Exception:
            pass
    return JSONResponse({"detail": code}, status_code=status)


class CallbackPrivacy:
    """Strip OAuth queries and hide disabled routes before credential middleware."""
    def __init__(self, app, routers=()):
        self.app = app
        self.routes = tuple(route for router in routers for route in router.routes)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope["path"].rstrip("/")
            if path == "/api/integrations/oauth/callback":
                raw = scope.get("query_string", b"")
                scope["query_string"] = b""
                scope.setdefault("state", {})["oauth_query"] = raw if len(raw) <= 8192 else b""
            # Older tool services share the internal prefix. Match only our own routes.
            if (path.startswith(("/api/integrations", "/internal/integrations"))
                    and not workspace_integrations_enabled()
                    and any(route.path_regex.fullmatch(path) and scope["method"] in route.methods
                            for route in self.routes)):
                response = JSONResponse({"detail": "Not Found"}, 404, headers={"Cache-Control": "no-store"})
                return await response(scope, receive, send)
        await self.app(scope, receive, send)


class IntegrationsDisabled(HTTPException):
    """Keep the standard 404 through the private route error filters."""


def require_integrations():
    if not workspace_integrations_enabled():
        raise IntegrationsDisabled(404, headers={"Cache-Control": "no-store"})


class _PrivateRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def safe(request):
            try:
                if self.path.endswith("/oauth/callback"):
                    # Uvicorn reads the scope again when sending response.start.
                    query = request.scope.get("state", {}).pop("oauth_query", request.scope.get("query_string", b""))
                    request.scope["query_string"] = b""
                    require_integrations()
                    require(len(query) <= 8192)
                    request.state.callback = QueryParams(query)
                response = await handler(request)
            except IntegrationsDisabled:
                raise
            except Exception as exc:
                response = _error(exc)
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            return response
        return safe


router = APIRouter(prefix="/api/integrations", route_class=_PrivateRoute,
                   dependencies=[Depends(require_integrations)])


def _role(org, subject):
    store = platform_link.platform_store()
    binding = store.resolve_active_identity_binding("auth0", subject)
    if binding and str(binding.platform_tenant_id) == str(org):
        return store.active_identity_role(binding.platform_tenant_id, binding.binding_id)


def _member(tenant=Depends(deps.require_active_tenant)):
    if (not deps.auth_live() or not isinstance(tenant, deps.TenantContext)
            or not tenant.subject or tenant.verified_demo or tenant.backedge
            or tenant.subject.startswith("leaf-investor-demo|") or tenant.tier == "guest"
            or tenant.org_id != str(tenant)
            or _role(tenant, tenant.subject) not in ("owner", "editor", "read_only", "reviewer")):
        raise HTTPException(403)
    return tenant


def _owner(tenant=Depends(_member)):
    if _role(tenant, tenant.subject) != "owner":
        raise HTTPException(403)
    return tenant_mcp._require_link_service(tenant_mcp._require_grant_owner(tenant))


def _tls(req):
    scheme = req.scope["scheme"]
    if os.getenv("LEAF_TRUST_FORWARDED_PROTO", "").lower() in ("1", "true", "yes", "on"):
        values = req.headers.getlist("x-forwarded-proto")
        if values:
            scheme = values[0] if len(values) == 1 else ""
    if scheme != "https":
        raise HTTPException(400)


async def _body(req: Request, tenant=Depends(_owner)):
    length = req.headers.get("content-length")
    require(length is None or (re.fullmatch("[0-9]{1,6}", length) and int(length) <= providers.MAX))
    raw = bytearray()
    async with asyncio.timeout(15):
        async for part in req.stream():
            require(len(raw) + len(part) <= providers.MAX)
            raw.extend(part)
    require(length is None or len(raw) == int(length))
    data = providers.decode(raw, "invalid_arguments") if raw else {}
    require(isinstance(data, dict))
    if "secret" in data or isinstance(data.get("auth"), dict) and "secret" in data["auth"]:
        _tls(req)
    return tenant, data


def _id(value):
    try:
        return UUID(value)
    except ValueError:
        raise HTTPException(404) from None


def _label(value):
    require(isinstance(value, str) and value.strip() and value.isprintable() and len(value) <= 80)
    return value


def _config(row):
    return dict(row["config_json"], require_approval_for_reads=row["require_approval_for_reads"])


def _input_fields(schema):
    """Offer simple fields only. Never copy defaults, examples or nested schemas."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return []
    props, required = schema.get("properties"), schema.get("required", [])
    if not isinstance(props, dict) or len(props) > 32 or not isinstance(required, list):
        return []
    if any(not isinstance(key, str) or key not in props for key in required):
        return []
    fields = []
    for name, field in props.items():
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", name):
            return []
        if re.search(r"secret|password|passwd|bearer|token|api[_-]?key|credential|authorization", name, re.I):
            return []
        if not isinstance(field, dict) or field.get("type") not in ("string", "integer", "number", "boolean"):
            return []
        if field.get("writeOnly") or field.get("format") == "password":
            return []
        fields.append(dict(name=name, type=field["type"], required=name in required))
    return fields


def _project(row):
    tools = providers.provider(row["kind"]).build_tools(_config(row))
    public = {k: row[k] for k in (
        "id", "slug", "label", "kind", "auth_type", "host", "state", "error_code",
        "require_approval_for_reads", "last_used_at", "created_at", "updated_at")}
    require(public["state"] in ("connected", "pending", "error"))
    public.update(last4=row["credential_last4"], tool_count=len(tools),
                  tools=[dict(tool_id=t["tool_id"], description=t["description"], effect=t["effect"],
                              fields=_input_fields(t.get("input_schema"))) for t in tools])
    return public


def _callback():
    origin = os.getenv("LEAF_APP_PUBLIC_BASE_URL", "").rstrip("/")
    require(origin.startswith("https://") and urlsplit(origin).path == "")
    providers.check_url(origin)
    return origin + "/api/integrations/oauth/callback"


def _oauth_transport():
    budget = providers.Budget()

    def send(method, url, *, timeout, stream, **kw):
        with providers.request(method, url, budget, **kw) as response:
            raw = providers.read(response, budget)
            providers.decode(raw)
            # Reuse the registry's bounded parser without retaining a live socket.
            buffered = requests.Response()
            buffered.status_code = response.status_code
            buffered._content = raw
            buffered._content_consumed = True
            return buffered
    return send


def _validate_issuer(issuer, meta):
    require(isinstance(meta.get("issuer"), str) and meta["issuer"].rstrip("/") == issuer, "upstream_error")
    for key in ("registration_endpoint", "authorization_endpoint", "token_endpoint", "revocation_endpoint"):
        if key in meta:
            providers.check_url(meta[key])


@providers.bounded
def _prepare(tenant, iid, url):
    providers.check_url(url)
    authorize, state, payload = tenant_mcp._prepare_connect(
        str(tenant), {"id": str(iid), "url": url}, _callback(),
        send=_oauth_transport(), validate=_validate_issuer)
    require(len(authorize) <= 8192, "upstream_error")
    providers.protect(authorize, payload)
    if payload.get("client_secret"):
        require(quote_plus(payload["client_secret"]) not in authorize, "upstream_credential_reflected")
    payload["subject"] = tenant.subject
    return authorize, (state, payload)


@router.get("")
def listing(tenant=Depends(_member)):
    with _connection() as conn:
        rows = _store().list_integrations(conn, str(tenant))
    return {"integrations": [_project(row) for row in rows], "limit": 25}


@router.post("", status_code=201)
def create(req: Request, parsed=Depends(_body)):
    tenant, data = parsed
    kind = data.get("kind")
    impl = providers.provider(kind)
    rest = kind == "rest_api"
    fields = {"base_url", "endpoints"} if rest else {"url"}
    require(not data.keys() - fields - {"label", "slug", "kind", "auth"})
    label = _label(data.get("label"))
    slug = data.get("slug", re.sub("[^a-z0-9]+", "-", label.lower()).strip("-")[:44].rstrip("-"))
    require(providers.canonical(slug, 44))
    auth = data.get("auth")
    require(isinstance(auth, dict))
    mode = auth.get("type")
    secret = auth.get("secret")
    allowed = {"type"}
    if mode in ("bearer", "api_key"):
        allowed.add("secret")
        require(isinstance(secret, str) and re.fullmatch(r"[!-~]{1,8192}", secret))
        if rest and mode == "api_key":
            allowed.add("header_name")
            require(auth.get("header_name") == "X-API-Key")
    require(auth.keys() == allowed)
    config = {k: data.get(k) for k in fields}
    config["auth_type"] = mode
    require(len(json.dumps(config)) <= providers.MAX)
    if secret:
        try:
            providers.protect([label, slug, config], secret)
        except Failure:
            raise Failure() from None
    impl.validate_config(config)
    url = config["base_url" if rest else "url"]
    iid = uuid4()
    pending = None
    if mode == "oauth2":
        _tls(req)
        authorize, pending = _prepare(tenant, iid, url)
    with _connection() as conn:
        row = _store().create_integration(
            conn, str(tenant), integration_id=iid, slug=slug, label=label, kind=kind,
            host=urlsplit(url).hostname, auth_type=mode, config_json=config,
            created_by=tenant.subject, secret=secret, pending=pending)
    return {"integration": _project(row), "authorize_url": authorize} if pending else _project(row)


def _get(tenant, iid):
    with _connection() as conn:
        return _store().get_integration(conn, str(tenant), _id(iid))


def _secret(row):
    with _connection() as conn:
        return _store().open_credential(conn, row["org_id"], row["id"])


def _update(row, **changes):
    with _connection() as conn:
        updated = _store().update_integration(conn, row["org_id"], row["id"],
                                              expected=row["updated_at"], **changes)
    return _project(updated)


@router.patch("/{iid}")
def patch(iid: str, parsed=Depends(_body)):
    tenant, data = parsed
    require(data and not data.keys() - {"label", "require_approval_for_reads", "endpoints", "secret"})
    row = _get(tenant, iid)
    if "label" in data:
        _label(data["label"])
    if "require_approval_for_reads" in data:
        require(type(data["require_approval_for_reads"]) is bool)
    if "endpoints" in data:
        require(row["kind"] == "rest_api")
        config = dict(row["config_json"], endpoints=data.pop("endpoints"))
        data["config_json"] = providers.provider(row["kind"]).validate_config(config)
    if "secret" in data:
        require(row["auth_type"] in ("api_key", "bearer") and isinstance(data["secret"], str)
                and re.fullmatch(r"[!-~]{1,8192}", data["secret"]))
        providers.protect([row["config_json"], _project(row),
                           {k: v for k, v in data.items() if k != "secret"}], data["secret"])
        if row["kind"] == "mcp_remote":
            data["config_json"] = dict(row["config_json"], tools=[])
    if row["state"] != "pending" and row["auth_type"] != "none" and ("label" in data or "config_json" in data):
        providers.protect({k: v for k, v in data.items() if k != "secret"}, _secret(row))
    return _update(row, **data)


@router.post("/{iid}/connect")
def connect(iid: str, req: Request, parsed=Depends(_body)):
    tenant, data = parsed
    require(not data)
    _tls(req)
    row = _get(tenant, iid)
    require(row["auth_type"] == "oauth2")
    authorize, flow = _prepare(tenant, row["id"], row["config_json"]["url"])
    with _connection() as conn:
        _store().save_pending(conn, row["org_id"], row["id"], *flow, expected=row["updated_at"])
    return {"authorize_url": authorize}


@providers.bounded
def _exchange(payload, code):
    return tenant_mcp._exchange_code(payload, code, send=_oauth_transport())


@router.get("/oauth/callback")
def callback(req: Request):
    _tls(req)
    q = req.state.callback
    require(deps.auth_live() and len(q.getlist("state")) == 1 and len(q["state"]) <= 128)
    with _connection() as conn:
        org, iid, version, payload = _store().pop_pending(conn, q["state"])
    require("error" not in q and len(q.getlist("code")) == 1 and 0 < len(q["code"]) <= 4096)
    subject = payload["subject"]
    active, tier = deps.resolve_active_platform_tenant_authority(subject)
    require(active == str(org) == payload["tenant_id"] and payload["server_id"] == str(iid)
            and payload["redirect_uri"] == _callback())
    tenant = _owner(_member(deps.TenantContext(active, org_id=active, subject=subject, tier=tier)))
    row = _get(tenant, str(iid))
    require(row["updated_at"] == version and row["auth_type"] == "oauth2"
            and row["config_json"]["url"] == payload["resource"])
    token = _exchange(payload, q["code"])
    secret = {k: payload[k] for k in ("resource", "client_id", "client_secret",
                                      "token_endpoint", "revocation_endpoint")}
    secret.update(access_token=token["access_token"], refresh_token=token.get("refresh_token"))
    require(secret["refresh_token"] is None or isinstance(secret["refresh_token"], str), "upstream_error")
    if "expires_in" in token:
        require(type(token["expires_in"]) in (int, float) and 0 < token["expires_in"] <= 31536000,
                "upstream_error")
        secret["expires_at"] = time.time() + token["expires_in"]
    providers.protect([row["config_json"], _project(row)], secret)
    _update(row, secret=secret, config_json=dict(row["config_json"], tools=[]))
    return Response(status_code=204)


@router.post("/{iid}/test")
def synchronize(iid: str, parsed=Depends(_body)):
    tenant, data = parsed
    require(not data)
    row = _get(tenant, iid)
    require(row["state"] in ("connected", "error"))
    changes = {}
    try:
        tools = providers.provider(row["kind"]).sync_tools(_config(row), _secret(row))
        if row["kind"] == "mcp_remote":
            changes["config_json"] = dict(row["config_json"], tools=tools)
    except Failure as exc:
        return _update(row, state="error", error_code=exc.code)
    except _store().VaultError:
        return _update(row, state="error", error_code="credential_unavailable")
    return _update(row, state="connected", error_code=None, **changes)


@providers.bounded
def _revoke(secret):
    if secret.get("revocation_endpoint"):
        body = {"token": secret.get("refresh_token") or secret["access_token"],
                "client_id": secret["client_id"], "client_secret": secret.get("client_secret")}
        with providers.request("POST", secret["revocation_endpoint"], providers.Budget(), data=body):
            pass


@router.delete("/{iid}", status_code=204)
def remove(iid: str, parsed=Depends(_body)):
    tenant, data = parsed
    require(not data)
    row = _get(tenant, iid)
    if row["auth_type"] == "oauth2" and row["state"] != "pending":
        try:
            _revoke(_secret(row))
        except Exception:
            pass  # Revocation is best effort. Local removal must still happen.
    with _connection() as conn:
        _store().delete_integration(conn, row["org_id"], row["id"])
    return Response(status_code=204)
