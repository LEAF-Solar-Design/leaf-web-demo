"""Per-tenant Claude grant linking (wave 4, CONTRACT-ADDENDUM §16).

The APP is a THIN PROXY to the harness per-tenant grant store — it NEVER persists,
logs, or echoes the token. The token flows app -> harness in ONE request body and is
never written to disk, a log line, or a response by this process. Status reads/echoes
carry only ``{linked, linked_at}`` (never the token).

    POST   /api/tenant/claude-grant  {token, kind?} -> §10 {linked:true, linked_at, kind}
    GET    /api/tenant/claude-grant                 -> §10 {linked:bool, linked_at, kind}
    DELETE /api/tenant/claude-grant                 -> §10 {linked:false, linked_at:null}
    GET    /api/tenant/model-route                  -> §10 {choice, options:[{id,label,available,health?}]}
    PUT    /api/tenant/model-route  {choice}        -> §10 {choice, options}; 409 when the
                                                       local model is not available here

Grant KIND (§17): "oauth" for an owner-attested Claude subscription,
or "api_key" for a tenant-owned Anthropic API key. POST may carry an optional ``kind``
(else the harness auto-detects from the token prefix); status echoes the linked ``kind``
(never the token).

Tenant identity is the usual ``require_tenant`` (X-Tenant-Id stub, or the live JWT
claim). Harness unreachable / not configured -> BROKER_UNREACHABLE envelope (HTTP 502).
"""
from __future__ import annotations

import logging
import os
import re
import urllib.parse
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictStr, model_validator

import deps
from envelopes import DEFAULT_HTTP_STATUS, ErrorCode, err_envelope, with_envelope_fields

router = APIRouter()
logger = logging.getLogger(__name__)


class GrantLinkRequest(BaseModel):
    token: str
    # Optional credential kind (§17): "oauth" (Claude subscription) or
    # "api_key" (tenant-owned API key). When omitted the harness AUTO-DETECTS from the token
    # prefix. Passed through to the harness; the token itself is never persisted app-side.
    kind: Optional[str] = None
    label: Optional[str] = None
    # OAuth mounts may join automatic routing only after the owner explicitly
    # attests which supported Claude subscription plan owns the credential.
    plan: Optional[Literal["pro", "max", "team", "enterprise"]] = None


class GrantActivateRequest(BaseModel):
    account_id: str


class ModelRouteRequest(BaseModel):
    """Workspace model switch. Only server-defined providers and model IDs."""
    model_config = ConfigDict(extra="forbid")

    choice: Literal["claude", "local_mini", "openai", "gateway", "local_device"]
    preset: Optional[Literal["openrouter"]] = None
    model: Optional[str] = None
    effort: Optional[Literal["low", "medium", "high"]] = None
    # local_device only: the caller's own LocalLink device (ownership is
    # checked server-side before anything is forwarded).
    device_id: Optional[StrictStr] = None
    label: Optional[StrictStr] = None
    offline_policy: Optional[Literal["ask", "credit_model"]] = None

    @model_validator(mode="after")
    def validate_selection(self):
        local_fields = {"device_id", "label", "offline_policy"}
        if self.choice == "local_device":
            import uuid

            if self.model_fields_set - {"choice", "model"} - local_fields:
                raise ValueError("Unexpected model settings")
            try:
                parsed = uuid.UUID(self.device_id or "")
            except ValueError:
                raise ValueError("Invalid device_id") from None
            if str(parsed) != (self.device_id or "").lower():
                raise ValueError("Invalid device_id")
            self.device_id = str(parsed)
            if not self.model or not re.fullmatch(r"[A-Za-z0-9._:/@-]{1,200}", self.model):
                raise ValueError("Invalid local model")
            if self.label is not None and not 1 <= len(self.label) <= 64:
                raise ValueError("Invalid label")
            if self.offline_policy is None:
                self.offline_policy = "ask"
        elif self.model_fields_set & local_fields:
            raise ValueError("Unexpected local device settings")
        elif self.choice == "gateway":
            if not self.model or not re.fullmatch(r"[a-zA-Z0-9._:/-]{1,128}", self.model):
                raise ValueError("Invalid gateway model")
        elif self.model_fields_set - {"choice"}:
            raise ValueError("Unexpected model settings")
        return self


def _harness_url() -> str:
    return os.environ.get("LEAF_AUTHOR_HARNESS_URL", "").rstrip("/")


def _unreachable(detail: str) -> JSONResponse:
    # Safe operational detail only. Callers never pass the request body or
    # token here, so production logs can diagnose the app-to-harness hop
    # without weakening the grant's write-only contract.
    logger.warning("Claude grant harness unreachable: %s", detail)
    return JSONResponse(
        status_code=DEFAULT_HTTP_STATUS[ErrorCode.BROKER_UNREACHABLE],  # 502
        content=err_envelope(ErrorCode.BROKER_UNREACHABLE,
                             f"author harness unreachable: {detail}", retryable=True),
    )


def _grant_admin_url(tenant: str) -> Optional[str]:
    base = _harness_url()
    if not base:
        return None
    return f"{base}/grants/{urllib.parse.quote(str(tenant), safe='')}"


def _require_grant_owner(tenant=Depends(deps.require_active_tenant)):
    """Require the tenant owner or a platform admin for grant administration.

    Auth-off keeps the hermetic demo contract unchanged. In live mode, resolve
    the binding and role again at the point of mutation so a recent revoke or
    tenant move fails closed before the harness receives any request.
    Platform admins need both admin tier and allowlist membership, and may
    administer grants only in their own tenant with an active binding role.
    """
    if not deps.auth_live():
        return tenant
    if not isinstance(tenant, deps.TenantContext) or not tenant.subject:
        raise HTTPException(status_code=403, detail="tenant owner authority required")
    try:
        import platform_link

        store = platform_link.platform_store()
        binding = store.resolve_active_identity_binding("auth0", tenant.subject)
        if binding is None or str(binding.platform_tenant_id) != str(tenant):
            raise HTTPException(status_code=403, detail="tenant owner authority required")
        role = store.active_identity_role(binding.platform_tenant_id, binding.binding_id)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - authority outages fail closed
        raise HTTPException(
            status_code=503,
            detail="platform identity binding authority is unavailable",
        ) from exc
    if role != "owner" and not (
        isinstance(role, str) and role
        and getattr(tenant, "tier", None) == "admin"
        and tenant.subject in deps.admin_subjects()
    ):
        raise HTTPException(status_code=403, detail="tenant owner authority required")
    return tenant


def _rejected(status_code: int) -> JSONResponse:
    """Preserve a harness client-error status without echoing its body."""
    return JSONResponse(
        status_code=status_code,
        content=err_envelope(
            ErrorCode.BAD_PARAMS,
            "Claude account request rejected",
            retryable=False,
        ),
    )


def _status_body(harness_json: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize the harness status into a §10-enveloped {linked, linked_at, kind}.
    Defensive: only these safe fields are surfaced, so a token can NEVER be echoed even if
    a future harness bug returned one. `kind` (§17) is the credential kind, never a secret."""
    safe_accounts = []
    raw_accounts = harness_json.get("accounts")
    if isinstance(raw_accounts, list):
        for account in raw_accounts:
            if not isinstance(account, dict):
                continue
            if (not isinstance(account.get("id"), str)
                    or not isinstance(account.get("label"), str)
                    or account.get("kind") not in {"oauth", "api_key"}):
                continue
            safe_accounts.append({
                "id": account["id"],
                "label": account["label"],
                "kind": account["kind"],
                "linked_at": account.get("linked_at")
                if isinstance(account.get("linked_at"), str) else None,
                "active": bool(account.get("active", False)),
                "plan": account.get("plan")
                if account.get("plan") in {"pro", "max", "team", "enterprise"} else None,
                "eligible": bool(account.get("eligible", False)),
                "usage_tokens": account.get("usage_tokens")
                if isinstance(account.get("usage_tokens"), int)
                and account.get("usage_tokens") >= 0 else 0,
                "cooldown_until": account.get("cooldown_until")
                if isinstance(account.get("cooldown_until"), str) else None,
            })
            code = account.get("auth_refused_code")
            if isinstance(code, str) and code in {"authentication_failed", "oauth_org_not_allowed"}:
                safe_accounts[-1]["auth_refused_code"] = code
                stamp = account.get("auth_refused_at")
                if isinstance(stamp, str) and len(stamp) <= 40 and any(separator in stamp for separator in ("T", "t", " ")):
                    try:
                        datetime.fromisoformat(stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp)
                    except ValueError:
                        pass
                    else:
                        safe_accounts[-1]["auth_refused_at"] = stamp
    return with_envelope_fields({
        "linked": bool(harness_json.get("linked", False)),
        "linked_at": harness_json.get("linked_at"),
        "kind": harness_json.get("kind"),
        "active_account_id": harness_json.get("active_account_id")
        if isinstance(harness_json.get("active_account_id"), str) else None,
        "accounts": safe_accounts,
    })


def _diagnostic_body(harness_json: Dict[str, Any]) -> Dict[str, Any]:
    """Whitelist the frozen token-free diagnostic schema.

    Unknown fields are discarded so a harness defect cannot expose a path,
    filename, token fact, or other storage detail through the app.
    """
    owner = harness_json.get("owner")
    persistence = harness_json.get("persistence")
    owner = owner if isinstance(owner, dict) else {}
    persistence = persistence if isinstance(persistence, dict) else {}
    return with_envelope_fields({
        "schema": "leaf.grant-diagnostic.v1",
        "linked": bool(harness_json.get("linked", False)),
        "kind": harness_json.get("kind")
        if harness_json.get("kind") in {"oauth", "api_key", "missing"} else "missing",
        "linked_at": harness_json.get("linked_at")
        if isinstance(harness_json.get("linked_at"), str) else None,
        "backend": "vault" if harness_json.get("backend") == "vault" else "file",
        "path_class": harness_json.get("path_class")
        if harness_json.get("path_class") in {"efs_access_point", "local_file", "environment"}
        else "local_file",
        "record_format": harness_json.get("record_format")
        if harness_json.get("record_format") in {
            "v1", "v2", "v3", "legacy", "environment", "missing", "invalid"
        } else "invalid",
        "legacy_fallback_present": bool(harness_json.get("legacy_fallback_present", False)),
        "owner": {
            "uid": owner.get("uid") if isinstance(owner.get("uid"), int) else None,
            "gid": owner.get("gid") if isinstance(owner.get("gid"), int) else None,
            "mode": owner.get("mode") if isinstance(owner.get("mode"), str) else None,
        },
        "persistence": {
            "atomic_publish": bool(persistence.get("atomic_publish", False)),
            "file_fsync": bool(persistence.get("file_fsync", False)),
            "directory_fsync": bool(persistence.get("directory_fsync", False)),
        },
        "degraded": bool(harness_json.get("degraded", True)),
    })



# --------------------------------------------------------------------------- #
# Staging-only free-grant loading (operator 12-16). Money and authority path.
# --------------------------------------------------------------------------- #
FREE_GRANT_ADMIN_MAX_USD = Decimal("25")


class FreeGrantLoadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    granted_usd: StrictStr
    reason: StrictStr


def _runtime_is_staging() -> bool:
    return os.environ.get("LEAF_RUNTIME_ENV", "").strip().lower() == "staging"


def _grant_rail_subjects() -> frozenset:
    """LEAF_STUDIO_GRANT_ADMIN_SUBJECTS: subjects allowed to call ONLY this rail (staging app task only).

    Narrower than LEAF_PLATFORM_ADMIN_SUBJECTS: membership grants no admin tier, role or other
    surface. Read at call time; empty or unset means nobody."""
    raw = os.environ.get("LEAF_STUDIO_GRANT_ADMIN_SUBJECTS", "")
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


@router.post("/api/admin/studio-free-grant/{org_id}")
def load_studio_free_grant(org_id: str, req: FreeGrantLoadRequest,
                           tenant=Depends(_require_grant_owner)):
    """Set a tenant's free-grant CUMULATIVE ceiling, staging only, with an audit row.

    Fails closed: 404 outside LEAF_RUNTIME_ENV=staging, 403 unless the caller holds
    grant-admin authority AND is a platform admin (admin tier plus allowlist), 422 on a
    bad amount, reason or org id. The audit row commits in the same transaction.
    """
    if not _runtime_is_staging():
        raise HTTPException(status_code=404, detail="not found")
    subject = getattr(tenant, "subject", None)
    rail_subject = isinstance(subject, str) and subject.strip() != "" and subject in _grant_rail_subjects()
    if deps.auth_live() and not (deps.is_platform_admin(tenant) or rail_subject):
        raise HTTPException(status_code=403, detail="platform admin authority required")
    reason = req.reason.strip()
    if not 1 <= len(reason) <= 200:
        raise HTTPException(status_code=422, detail="reason must be 1 to 200 characters")
    try:
        amount = Decimal(req.granted_usd.strip()).quantize(Decimal("0.000001"))
    except (InvalidOperation, ValueError):
        raise HTTPException(status_code=422, detail="granted_usd must be a decimal string") from None
    if not amount.is_finite() or not Decimal("0") <= amount <= FREE_GRANT_ADMIN_MAX_USD:
        raise HTTPException(status_code=422, detail=f"granted_usd must be 0 to {FREE_GRANT_ADMIN_MAX_USD}")
    import uuid  # noqa: PLC0415
    import platform_link  # noqa: PLC0415
    from psycopg.types.json import Jsonb  # noqa: PLC0415
    platform_link._load_platform()  # registers the leaf_platform package alias
    from leaf_platform import studio_credits, studio_free_grants  # noqa: PLC0415
    try:
        principal = studio_free_grants.principal(org_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="org_id must be a UUID") from None
    audit_id = str(uuid.uuid4())

    def audit(conn, old_granted, account) -> None:
        event = {"kind": "studio_free_grant_admin_set", "audit_id": audit_id,
                 "target_org_id": str(principal.id).split(":", 1)[-1],
                 "actor_subject": getattr(tenant, "subject", None), "actor_tenant": str(tenant),
                 "old_granted_usd": str(old_granted), "new_granted_usd": str(account.granted_usd),
                 "settled_usd": str(account.settled_usd), "reason": reason,
                 "ts": datetime.utcnow().isoformat(timespec="milliseconds") + "Z"}
        conn.execute(
            "INSERT INTO agent_gate_audit_events (tenant_id, session_id, turn_id, kind, event) "
            "VALUES (%s, NULL, NULL, %s, %s)",
            (event["target_org_id"], event["kind"], Jsonb(event)))

    try:
        with platform_link.platform_db().connection() as conn:
            account = studio_credits.set_granted(conn, principal, granted_usd=amount, audit=audit)
    except studio_credits.AccountNotFound:
        raise HTTPException(status_code=404, detail="free grant account not found") from None
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)[:200]) from None
    logger.warning("studio free grant set by platform admin audit_id=%s", audit_id)
    return {"audit_id": audit_id, "granted_usd": str(account.granted_usd),
            "settled_usd": str(account.settled_usd),
            "remaining_usd": str(account.granted_usd - account.settled_usd)}


@router.get("/api/tenant/claude-grant/diagnostic")
def grant_diagnostic(tenant=Depends(_require_grant_owner)):
    """Return authenticated, token-free grant storage diagnostics."""
    url = _grant_admin_url(str(tenant))
    if url is None:
        return _unreachable("LEAF_AUTHOR_HARNESS_URL not configured")
    try:
        import requests
        import broker_client
        r = requests.get(
            f"{url}/diagnostic",
            headers=broker_client.harness_headers(),
            timeout=30,
        )
    except Exception as exc:  # noqa: BLE001
        return _unreachable(f"harness request failed: {type(exc).__name__}")
    if r.status_code >= 500:
        return _unreachable(f"harness returned HTTP {r.status_code}")
    try:
        hj = r.json()
    except ValueError:
        return _unreachable("harness returned non-JSON")
    return deps.tenant_echo(_diagnostic_body(hj), tenant)


@router.post("/api/tenant/claude-grant")
def link_grant(req: GrantLinkRequest, tenant=Depends(_require_grant_owner)):
    """Mount a supported Claude subscription or API grant for THIS tenant. The token is
    forwarded to the harness store in this one request and is NEVER persisted, logged,
    or echoed by the app."""
    url = _grant_admin_url(str(tenant))
    if url is None:
        return _unreachable("LEAF_AUTHOR_HARNESS_URL not configured")
    # Forward the token (+ optional kind) in ONE request; kind is included only when the
    # caller set it, so the harness auto-detects otherwise. The token is NEVER persisted,
    # logged, or echoed by the app.
    payload: Dict[str, Any] = {"token": req.token}
    if req.kind is not None:
        payload["kind"] = req.kind
    if req.label is not None:
        payload["label"] = req.label
    if req.plan is not None:
        payload["plan"] = req.plan
    try:
        import requests
        import broker_client
        r = requests.put(url, json=payload, headers=broker_client.harness_headers(), timeout=30)
    except Exception as exc:  # noqa: BLE001  (connection/timeout/etc.)
        return _unreachable(f"harness request failed: {type(exc).__name__}")
    if r.status_code >= 500:
        return _unreachable(f"harness returned HTTP {r.status_code}")
    if r.status_code >= 400:
        return _rejected(r.status_code)
    try:
        hj = r.json()
    except ValueError:
        return _unreachable("harness returned non-JSON")
    _emit_grant_event("grant.linked", tenant, hj, req.kind)
    return deps.tenant_echo(_status_body(hj), tenant)


# The only kind vocabulary telemetry may carry: the request model accepts any
# string (the harness ignores invalid values and auto-detects), so emitting a
# raw req.kind would let a caller place arbitrary text (or a token) into
# telemetry (review #426 round-1 blocker 3).
_GRANT_KINDS = frozenset({"oauth", "api_key"})


def _emit_grant_event(name: str, tenant, harness_body, requested_kind=None) -> None:
    """Best-effort grant.linked / grant.unlinked product event (P2): the
    unlock for Build + chat. `kind` is ALLOWLISTED: the harness response's
    kind wins when valid, else a valid requested kind, else the label is
    omitted entirely. NEVER the token; NEVER raises."""
    try:
        import telemetry_sink

        kind = None
        if isinstance(harness_body, dict):
            for key in ("kind", "grant_kind"):
                if harness_body.get(key) in _GRANT_KINDS:
                    kind = harness_body[key]
                    break
        if kind is None and requested_kind in _GRANT_KINDS:
            kind = requested_kind
        tid = str(tenant)
        telemetry_sink.emit(
            name,
            tenant_id=tid,
            tenant_kind="guest" if tid.startswith("guest-") else "account",
            session_id="server",
            labels={"kind": kind} if kind else None,
        )
    except Exception:  # noqa: BLE001 - telemetry never touches the grant flow
        pass


@router.patch("/api/tenant/claude-grant")
def activate_grant(req: GrantActivateRequest, tenant=Depends(_require_grant_owner)):
    """Select one of THIS tenant's linked accounts as the authoring credential."""
    url = _grant_admin_url(str(tenant))
    if url is None:
        return _unreachable("LEAF_AUTHOR_HARNESS_URL not configured")
    try:
        import requests
        import broker_client
        r = requests.patch(
            url,
            json={"account_id": req.account_id},
            headers=broker_client.harness_headers(),
            timeout=30,
        )
    except Exception as exc:  # noqa: BLE001
        return _unreachable(f"harness request failed: {type(exc).__name__}")
    if r.status_code >= 500:
        return _unreachable(f"harness returned HTTP {r.status_code}")
    if r.status_code >= 400:
        return _rejected(r.status_code)
    try:
        hj = r.json()
    except ValueError:
        return _unreachable("harness returned non-JSON")
    return deps.tenant_echo(_status_body(hj), tenant)


@router.get("/api/tenant/claude-grant")
def grant_status(tenant=Depends(_require_grant_owner)):
    """Whether THIS tenant has a linked grant. Never returns the token."""
    url = _grant_admin_url(str(tenant))
    if url is None:
        return _unreachable("LEAF_AUTHOR_HARNESS_URL not configured")
    try:
        import requests
        import broker_client
        hdrs = broker_client.harness_headers()
        r = requests.get(url, headers=hdrs, timeout=30)
    except Exception as exc:  # noqa: BLE001
        return _unreachable(f"harness request failed: {type(exc).__name__}")
    if r.status_code >= 500:
        return _unreachable(f"harness returned HTTP {r.status_code}")
    try:
        hj = r.json()
    except ValueError:
        return _unreachable("harness returned non-JSON")
    return deps.tenant_echo(_status_body(hj), tenant)


@router.delete("/api/tenant/claude-grant")
def unlink_grant(account_id: Optional[str] = None, tenant=Depends(_require_grant_owner)):
    """Unlink THIS tenant's grant."""
    url = _grant_admin_url(str(tenant))
    if url is None:
        return _unreachable("LEAF_AUTHOR_HARNESS_URL not configured")
    try:
        import requests
        import broker_client
        params = {"account_id": account_id} if account_id else None
        r = requests.delete(url, params=params, headers=broker_client.harness_headers(), timeout=30)
    except Exception as exc:  # noqa: BLE001
        return _unreachable(f"harness request failed: {type(exc).__name__}")
    if r.status_code >= 500:
        return _unreachable(f"harness returned HTTP {r.status_code}")
    if r.status_code >= 400:
        return _rejected(r.status_code)
    try:
        hj = r.json()
    except ValueError:
        # a bodyless 200/204 delete is fine -> report unlinked.
        hj = {"linked": False, "linked_at": None}
    _emit_grant_event("grant.unlinked", tenant, hj)
    return deps.tenant_echo(_status_body(hj), tenant)


def _library_action(tenant, body):
    import broker_client
    import platform_link
    import requests
    from uuid import UUID

    # Resolve ownership again after the upload. Neither the tenant nor the
    # organization is accepted from the file or from model-supplied fields.
    owner = str(_require_grant_owner(tenant))
    if not deps.auth_live() or not re.fullmatch(r"[0-9a-f-]{36}", owner) or str(UUID(owner)) != owner:
        raise HTTPException(403, "Active organization owner required")
    action = body.get("command") if isinstance(body, dict) else None
    if action not in ("review", "publish", "status", "withdraw"):
        raise HTTPException(400, "Unknown library command")
    keys = {"command"}
    if action in ("publish", "withdraw"):
        keys.add("expected")
        if not re.fullmatch("[a-f0-9]{64}", str(body.get("expected"))):
            raise HTTPException(400, "Review the current library first")
    if action in ("review", "publish"):
        keys.add("draft")
        draft = body.get("draft")
        if not isinstance(draft, dict) or set(draft) != {"project_ids", "expires_at", "entries"}:
            raise HTTPException(400, "Provide projects, expiry and entries")
        projects = draft["project_ids"]
        if not isinstance(projects, list) or not 1 <= len(projects) <= 256:
            raise HTTPException(400, "Select projects")
        try:
            binding = platform_link.resolve_caller_binding(tenant)
            if not binding:
                raise ValueError()
            for project in projects:
                if (str(UUID(project)) != project or
                        platform_link.require_project_access(tenant, project, write=True, binding=binding) != owner):
                    raise ValueError()
        except Exception:
            raise HTTPException(403, "Project access required") from None
        body = {**body, "draft": {**draft, "tenant_id": owner, "organization_id": owner,
                                 "schema": "studio.project-library.v1"}}
    if set(body) != keys:
        raise HTTPException(400, "Invalid library request")
    headers = broker_client.harness_headers()
    url = _harness_url()
    if not headers or not url:
        raise HTTPException(503, "Library service unavailable")
    try:
        response = requests.post(url + "/internal/studio-library", headers={**headers, "X-Tenant-Id": owner},
                                 json=body, timeout=15, allow_redirects=False)
        if response.status_code == 409:
            raise HTTPException(409, "Review the pack, project scope and current model connection")
        if response.status_code != 200:
            raise ValueError()
        result = response.json()
        fields = {"review": ("review", "installed", "entries", "host", "model"),
                  "publish": ("installed", "previous"), "withdraw": ("withdrawn",),
                  "status": ("installed",)}[action]
        if action == "status" and isinstance(result.get("templates"), list):
            fields += ("templates",)
        return JSONResponse({k: result[k] for k in fields}, headers={"Cache-Control": "private, no-store"})
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Library service unavailable. Check status before retrying") from None


@router.post("/api/tenant/studio-library")
async def studio_library(request: Request, tenant=Depends(_require_grant_owner)):
    import json
    from starlette.concurrency import run_in_threadpool

    if not deps.auth_live():
        raise HTTPException(403, "Sign in to manage private libraries")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Send a JSON request")
    raw = bytearray()
    async for part in request.stream():
        if len(raw) + len(part) > 2 * 1024 * 1024:
            raise HTTPException(413, "Library upload too large")
        raw.extend(part)

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError()
        return obj

    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise HTTPException(400, "Invalid library JSON") from None
    return await run_in_threadpool(_library_action, tenant, body)


def _model_route_url(tenant: str) -> Optional[str]:
    base = _harness_url()
    if not base:
        return None
    return f"{base}/model-route/{urllib.parse.quote(str(tenant), safe='')}"


_MODEL_ROUTE_OPTION_KEYS = ("id", "label", "available", "health")


def _model_route_body(harness_json: Any) -> Dict[str, Any]:
    """Whitelist the harness model-route answer to exactly {choice, options}.

    Each option keeps only id, label, available and health; unknown keys
    (endpoints, hostnames, anything a future harness adds) are dropped."""
    hj = harness_json if isinstance(harness_json, dict) else {}
    choice = hj.get("choice")
    options = []
    raw_options = hj.get("options")
    if isinstance(raw_options, list):
        for option in raw_options:
            if not isinstance(option, dict):
                continue
            options.append({k: option[k] for k in _MODEL_ROUTE_OPTION_KEYS if k in option})
    extra = {}
    gateway = hj.get("gateway")
    if isinstance(gateway, dict):
        extra["gateway"] = {k: gateway[k] for k in ("preset", "model", "effort", "author_supported")
                            if type(gateway.get(k)) in (str, bool)}
    if isinstance(hj.get("gateway_presets"), list):
        extra["gateway_presets"] = [{k: p[k] for k in ("id", "label", "available")
                                     if type(p.get(k)) in (str, bool)}
                                    for p in hj["gateway_presets"] if isinstance(p, dict)]
    return with_envelope_fields({
        **extra,
        "choice": choice if isinstance(choice, str) else "claude",
        "options": options,
    })


def _gateway_rejection(response):
    status = response.status_code if response.status_code in (400, 403, 409, 429) else 503
    try:
        code = response.json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        code = None
    if code not in ("provider_model_tools_required", "provider_auth_unavailable", "provider_cost_unknown", "provider_spend_cap_unconfigured",
                    "provider_model_author_unsupported", "llm_rate_limited", "llm_quota_exhausted",
                    "invalid_effort", "invalid_gateway_route", "invalid_gateway_preset"):
        code = "provider_temporarily_unavailable"
    retry = getattr(response, "headers", {}).get("Retry-After", "")
    return JSONResponse(status_code=status, content={"error": {"code": code}},
                        headers={"Retry-After": retry} if re.fullmatch(r"[0-9]{1,6}", retry) else {})


@router.get("/api/tenant/model-route/models")
def gateway_models(preset: Literal["openrouter"] = "openrouter",
                   tenant=Depends(_require_grant_owner)):
    import requests
    import broker_client
    url = _model_route_url(str(tenant))
    if not url:
        return _unreachable("Model catalog unavailable")
    try:
        hdrs = {**broker_client.harness_headers(), **broker_client.openrouter_gateway_headers(str(tenant))}
        response = requests.get(f"{url}/models?preset={preset}", headers=hdrs,
                                timeout=30, allow_redirects=False)
        if response.status_code != 200:
            return _gateway_rejection(response)
        rows = response.json()["models"]
        if not isinstance(rows, list):
            raise ValueError()
    except (requests.RequestException, KeyError, TypeError, ValueError):
        return _unreachable("Model catalog unavailable")
    models = []
    for row in rows:
        if not isinstance(row, dict) or row.get("supports_tools") is not True or not isinstance(row.get("id"), str):
            continue
        model = {k: row[k] for k in ("id", "label", "supports_tools", "author_supported", "context_length")
                 if type(row.get(k)) in (str, bool, int)}
        efforts = row.get("efforts")
        model["efforts"] = [e for e in efforts if e in ("low", "medium", "high")] if isinstance(efforts, list) else []
        models.append(model)
    return deps.tenant_echo(with_envelope_fields({"models": models}), tenant)


def _route_subject(tenant) -> Optional[str]:
    """The verified user subject of this request, or None.

    Only a live, authority-resolved JWT account has one; API keys, service
    principals, back edges, demo and investor contexts do not. Never read from
    the request body or a client header."""
    if (not deps.auth_live() or not isinstance(tenant, deps.TenantContext)
            or tenant.authority_resolved is not True or tenant.verified_demo or tenant.backedge):
        return None
    import investor_demo

    if investor_demo.is_investor_context(tenant):
        return None
    subject = tenant.subject
    if not isinstance(subject, str) or not subject.strip() or not tenant.tenant_id.strip():
        return None
    return subject


def _model_route_headers(tenant, subject: Optional[str]) -> Dict[str, str]:
    """Harness headers; X-Leaf-Subject is only ever the verified subject."""
    import broker_client

    hdrs = {**broker_client.harness_headers(), **broker_client.openrouter_gateway_headers(str(tenant))}
    hdrs = {k: v for k, v in hdrs.items() if k.lower() != "x-leaf-subject"}
    if subject:
        hdrs["X-Leaf-Subject"] = subject
    return hdrs


def _local_device_refusal(req: ModelRouteRequest, tenant, subject: Optional[str]) -> Optional[JSONResponse]:
    """Refuse a local_device route unless the verified subject owns a live device."""
    if req.choice != "local_device":
        return None
    if not subject:
        return JSONResponse(status_code=403, content={"code": "local_device_requires_user"})
    try:
        import link_device_store

        row = link_device_store.get_owned_device(tenant.tenant_id, subject, req.device_id)
        revoked = row is None or link_device_store.is_revoked(row)
    except Exception as exc:  # noqa: BLE001 - registry outages fail closed
        logger.warning("link device registry unavailable exception_type=%s", type(exc).__name__)
        return JSONResponse(status_code=503, content={"code": "service_unavailable"})
    if revoked:
        return JSONResponse(status_code=404, content={"code": "device_not_found"})
    return None


@router.get("/api/tenant/model-route")
def model_route_status(tenant=Depends(_require_grant_owner)):
    """Workspace provider selection and available choices."""
    url = _model_route_url(str(tenant))
    if url is None:
        return _unreachable("LEAF_AUTHOR_HARNESS_URL not configured")
    try:
        import requests
        hdrs = _model_route_headers(tenant, _route_subject(tenant))
        r = requests.get(url, headers=hdrs, timeout=30)
    except Exception as exc:  # noqa: BLE001
        return _unreachable(f"harness request failed: {type(exc).__name__}")
    if r.status_code >= 500:
        return _unreachable(f"harness returned HTTP {r.status_code}")
    if r.status_code >= 400:
        return _rejected(r.status_code)
    try:
        hj = r.json()
    except ValueError:
        return _unreachable("harness returned non-JSON")
    return deps.tenant_echo(_model_route_body(hj), tenant)


@router.put("/api/tenant/model-route")
def set_model_route(req: ModelRouteRequest, tenant=Depends(_require_grant_owner)):
    """Select a server-defined workspace provider preset."""
    subject = _route_subject(tenant)
    refusal = _local_device_refusal(req, tenant, subject)
    if refusal is not None:
        return refusal
    url = _model_route_url(str(tenant))
    if url is None:
        return _unreachable("LEAF_AUTHOR_HARNESS_URL not configured")
    try:
        import requests
        hdrs = _model_route_headers(tenant, subject)
        r = requests.put(
            url,
            json=req.model_dump(exclude_none=True),
            headers=hdrs,
            timeout=30,
        )
    except Exception as exc:  # noqa: BLE001
        return _unreachable(f"harness request failed: {type(exc).__name__}")
    if req.choice == "gateway" and r.status_code != 200:
        return _gateway_rejection(r)
    if r.status_code >= 500:
        return _unreachable(f"harness returned HTTP {r.status_code}")
    if r.status_code == 409:
        return JSONResponse(
            status_code=409,
            content=err_envelope(
                ErrorCode.BAD_PARAMS,
                "the local model is not available on this deployment",
                retryable=False,
            ),
        )
    if r.status_code >= 400:
        return _rejected(r.status_code)
    try:
        hj = r.json()
    except ValueError:
        return _unreachable("harness returned non-JSON")
    return deps.tenant_echo(_model_route_body(hj), tenant)
