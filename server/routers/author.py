"""POST /api/author — generate a tool, PERSIST its file, register it.

The generated `code` (the actual tool body) is written to a real file under
server/authored/ and `tool['entry']` is pointed at it, so the dynamic loader
runs THAT FILE instead of throwing the code away and re-dispatching to a
pre-coded primitive. An advisory static scan (SPEC §10.2) is attached to the
provenance + preview.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import re
import subprocess
import threading
import time
import unicodedata
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from pydantic import (BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr,
                      field_validator)

import agent_gate
import author_quota
import catalog
import customization_flags
import customization_service
from branch_tools import online_signer, plan_export, tenant_catalog, tenant_publish, ui_save_validate
import broker_client
import deps
import entitlements
from customization_authority import AuthorityError, PublishRequest
from customization_models import ChangeSetConflictError, ChangeSetNotFoundError, IdempotencyReplayError
from customization_service import CustomizationServiceError, CustomizationService
from customization_flags import enabled as customization_enabled
from deps import fb
from envelopes import ErrorCode, error_obj, with_envelope_fields
from tenant_id_validator import is_valid_tenant_id
import tool_record_fields
import tool_envelopes
import turn_runner
from tool_record_fields import ToolRecordFieldError
from tool_validate import static_scan

router = APIRouter()

_LOG = logging.getLogger(__name__)

SERVER_DIR = Path(__file__).resolve().parent.parent
AUTHORED_DIR = SERVER_DIR / "authored"

# App-proxy error name for "the tenant has not linked a Claude grant" (Concern-2).
# DELIBERATELY NOT added to the frozen §10 `error.error_code` enum — it is surfaced
# additively (top-level `grant_required: true` + `reason`) so the frontend can key on
# it while the §10 `error` object still carries a valid enum code (BAD_PARAMS). See
# CONTRACT-ADDENDUM §16.
GRANT_REQUIRED = "GRANT_REQUIRED"

# The single authoring-quota principal used when auth is off. An unauthenticated
# deployment has no verified tenant to meter — the id arrives in a request header
# the caller controls — so the open lane shares one budget rather than handing a
# fresh one to every id someone invents.
ANONYMOUS_QUOTA_PRINCIPAL = "_anonymous"

# Bound the tool-description so an unbounded body can't exhaust the author /
# templater / harness pipeline (security-audit F15). An over-cap body is rejected at
# the validation layer before any harness/template work runs.
MAX_AUTHOR_DESCRIPTION = 8_000
DEFAULT_AUTHOR_TIMEOUT_S = 120.0
AUTHOR_STATUS_GUIDANCE = "Progress shows live on the build card. Do not state build, compile or publish status, and do not promise to check later."


class _AuthorFields(BaseModel):
    description: str = Field(..., max_length=MAX_AUTHOR_DESCRIPTION)
    mode: Literal["build", "one_off"] = "build"
    target_tool_name: str | None = Field(default=None, min_length=1, max_length=64)
    target: Literal["studio", "branch", "archicad", "revit"] | None = None
    # Optional presentation the author chooses for the tool record itself (see
    # server/tool_record_fields.py). Length-bounded here as well as validated
    # there, so an over-long body is rejected before any validator runs.
    icon: str | None = Field(default=None, max_length=tool_record_fields.MAX_ICON_LEN)
    placement: Dict[str, Any] | None = None
    # The one pinned intake an authored tool may request instead of the drawing
    # intake: the tenant's own stored W1 design graph (server/solar_authored_graph.py).
    graph_input: Any = None
    # Optional per-turn USD cap (P4-S2c). Money path, fails closed: a PRESENT
    # value must be a finite JSON number > 0; a string, bool or explicit null is
    # a 422. Absent stays None (defaults are not validated). The route clamps it
    # and never lets it widen the authority turn's recorded budget.
    budget_usd: StrictFloat | StrictInt | None = None

    @field_validator("budget_usd", mode="before")
    @classmethod
    def _budget_usd_finite_positive(cls, value: Any) -> Any:
        # A PRESENT value only (absent defaults are never validated): an explicit
        # null, a bool or a string is refused, never coerced.
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("budget_usd must be a JSON number")
        try:
            finite = math.isfinite(float(value))
        except OverflowError:
            finite = True  # a huge integer is finite; the clamp bounds it
        if not finite or value <= 0:
            raise ValueError("budget_usd must be a finite number greater than 0")
        return value


class AuthorRequest(_AuthorFields):
    # A plan-bound build sends only the binding; the description comes from the
    # approved plan. Every other caller must still send one (checked in author()).
    description: str = Field("", max_length=MAX_AUTHOR_DESCRIPTION)
    # Legacy callers could send arbitrary extras. Interpret these only when
    # this tenant uses plan-bound authoring.
    plan_confirmation_id: Any = None
    retry_of_change_set_id: Any = None


class StageRequest(_AuthorFields):
    mode: str = Field(..., max_length=20)
    idempotency_key: str = Field(..., min_length=1, max_length=200)

    class Config:
        extra = "forbid"


def _effective_author_budget(req_budget: Any, tenant_id: str,
                             authority_session_id: str | None,
                             authority_turn_id: str | None) -> Decimal | None:
    """The USD cap an author call runs under. NEVER wider than the authority
    turn's recorded budget: an omitted request budget inherits it, a larger one
    is cut to it. With no recorded budget the clamped request value stands."""
    req_clamped = turn_runner.clamp_turn_budget(req_budget)
    recorded = (turn_runner.turn_budget(tenant_id, authority_session_id, authority_turn_id)
                if authority_session_id and authority_turn_id else None)
    if recorded is not None:
        return recorded if req_clamped is None else min(req_clamped, recorded)
    return req_clamped


# Optional cross-worker lookup (S3/S5 plug in a trial or usage key resolver):
# (tenant_id, authority_session_id, authority_turn_id) -> grant dict or None.
_resolve_author_credential_grant = None


def _server_credential_grant(tenant_id: str, authority_session_id: str | None,
                             authority_turn_id: str | None) -> Dict[str, Any] | None:
    """The active authority turn's per-turn credential grant, resolved server
    side ONLY (never from a client body). Never logged."""
    if not authority_session_id or not authority_turn_id:
        return None
    grant = turn_runner.active_turn_credential_grant(
        tenant_id, authority_session_id, authority_turn_id)
    if grant is None and callable(_resolve_author_credential_grant):
        try:
            grant = _resolve_author_credential_grant(
                tenant_id, authority_session_id, authority_turn_id)
        except Exception:  # noqa: BLE001 - an unresolvable grant falls back to the tenant's own
            grant = None
    return dict(grant) if isinstance(grant, dict) else None


def _free_grant_author_gate(tenant: Any, authority_session_id: str | None,
                            authority_turn_id: str | None,
                            effective_budget: Decimal | None) -> Decimal | None | JSONResponse:
    """Studio Lite free AI grant (money path): an author call spends Leaf
    money only inside its authority turn's open grant hold, and then runs
    synchronously under a budget no wider than that hold. A free-grant org
    whose grant is used up gets 402 ``ai_free_credit_used``. Returns the
    (possibly narrowed) budget, or the refusal response."""
    import studio_paid_turns  # noqa: PLC0415 - lazy money-path import

    try:
        held = studio_paid_turns.author_grant(
            tenant, authority_session_id, authority_turn_id)
    except studio_paid_turns.GrantRefused as refusal:
        return studio_paid_turns.free_credit_used_response(refusal)
    if held is None:
        return effective_budget
    return held.hold_usd if effective_budget is None else min(effective_budget, held.hold_usd)


LOCAL_TURN_NO_HOSTED_BUILD = "local_turn_no_hosted_build"
LOCAL_TURN_NO_HOSTED_BUILD_MESSAGE = (
    "Builds run on Leaf Automation's hosted models. Switch this turn to the credit model to build.")
AUTHOR_BUDGET_REQUIRED = "author_budget_required"
AUTHOR_BUDGET_REQUIRED_MESSAGE = "This build has no run budget. Send the message again to build."


def _author_money_refusal(status: int, code: str, error_code: str, message: str) -> JSONResponse:
    """Refused before any harness call or enqueue: nothing was spent."""
    return JSONResponse(status_code=status, content=with_envelope_fields({
        "tool": None, "code": None, "preview": message, "source": code, "static_scan": [],
        "error_code": code, "reason_code": code, "harness_not_called": True,
        "error": error_obj(error_code, message, retryable=False),
    }))


def _local_turn_author_refusal(tenant_id: str, authority_session_id: str | None,
                               authority_turn_id: str | None) -> JSONResponse | None:
    """Money path (S5d), defense in depth behind the harness's own refusal: a
    build bound to an in-flight local_device turn (that turn holds no
    reservation) is refused 409 ``local_turn_no_hosted_build``."""
    if turn_runner.active_turn_route_kind(
            tenant_id, authority_session_id, authority_turn_id) != "local_device":
        return None
    return _author_money_refusal(409, LOCAL_TURN_NO_HOSTED_BUILD, ErrorCode.BAD_PARAMS,
                                 LOCAL_TURN_NO_HOSTED_BUILD_MESSAGE)


def _unbudgeted_usage_author_refusal(tenant: Any, authority_session_id: str | None,
                                     authority_turn_id: str | None,
                                     effective_budget: Decimal | None) -> JSONResponse | None:
    """Money path (S5d): a turn-bound author call (both authority ids) with no
    budget, no per-turn credential grant, auth live and a UUID tenant whose
    Studio plan is ``studio_usage`` (Leaf-paid usage, which every hosted turn
    reserves and meters) is refused 402 ``author_budget_required`` instead of
    being enqueued unbudgeted. An unreadable plan refuses too (fail closed)."""
    if effective_budget is not None or not (authority_session_id and authority_turn_id):
        return None
    if getattr(tenant, "verified_demo", False) or getattr(tenant, "verified_trial", False):
        return None  # reserve_turn never holds for these either
    if not deps.auth_live() or _server_credential_grant(
            str(tenant).strip(), authority_session_id, authority_turn_id) is not None:
        return None
    try:
        org = UUID(str(tenant).strip())
    except ValueError:
        return None  # no platform billing account: nothing Leaf-paid to reserve
    try:
        import studio_paid_turns  # noqa: PLC0415 - lazy money-path import
        from leaf_platform import studio_stripe  # noqa: PLC0415
        with studio_paid_turns.platform_link.platform_db().connection() as conn:
            requires_budget = studio_stripe.account_summary(conn, org)["plan"] == "studio_usage"
    except Exception:  # noqa: BLE001 - fail closed for money; never echo the cause
        requires_budget = True
    if not requires_budget:
        return None
    return _author_money_refusal(402, AUTHOR_BUDGET_REQUIRED, ErrorCode.LLM_QUOTA_EXHAUSTED,
                                 AUTHOR_BUDGET_REQUIRED_MESSAGE)


def _finite_cost(value: Any) -> float | None:
    """A reported USD spend: a finite JSON number >= 0 (never bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    cost = float(value)
    return cost if math.isfinite(cost) and cost >= 0 else None


def _stage_targets(req: _AuthorFields, plan_mode: bool) -> dict[str, str]:
    if req.target in ("archicad", "revit") and req.mode != "build":
        raise CustomizationServiceError(f"{req.target}_target_unavailable", 422)
    if plan_mode:
        targets = {}
        for field in ("target", "target_tool_name"):
            if field in req.model_fields_set:
                value = getattr(req, field)
                if value is None:
                    raise CustomizationServiceError("plan_binding_mismatch", 422)
                targets[field] = value
        return targets
    targets = {"target_tool_name": req.target_tool_name} if req.target_tool_name else {}
    if req.target in ("branch", "archicad", "revit"):
        targets["target"] = req.target
    return targets


class StageRecoveryRequest(BaseModel):
    idempotency_key: StrictStr | None = Field(default=None, min_length=1, max_length=200)
    change_set_id: StrictStr | None = Field(default=None, min_length=36, max_length=36)
    retry: StrictBool = False
    expected_version: StrictInt | None = Field(default=None, ge=0)
    expected_attempt: StrictInt | None = Field(default=None, ge=0)

    class Config:
        extra = "forbid"


class RegisterRequest(BaseModel):
    change_set_id: str
    staged_commit: str
    catalog_digest: str
    platform_release: str
    workspace_contract_digest: str
    confirmation_id: str
    idempotency_key: str = Field(..., min_length=1, max_length=200)

    class Config:
        extra = "forbid"


class PublicationRequest(BaseModel):
    change_set_id: str = Field(..., min_length=36, max_length=36)

    class Config:
        extra = "forbid"


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    change_set_id: UUID
    staged_commit: StrictStr = Field(min_length=40, max_length=40, pattern=r"^[0-9a-fA-F]{40}$")
    catalog_digest: StrictStr = Field(max_length=128)
    decision: Literal["approve", "request_changes"]
    comment: StrictStr | None = Field(default=None, max_length=500)

    @field_validator("comment")
    @classmethod
    def strip_controls(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return "".join(ch for ch in value if ch == "\n" or unicodedata.category(ch) != "Cc")


class RollbackRequest(BaseModel):
    change_set_id: str
    idempotency_key: str = Field(..., min_length=1, max_length=200)

    class Config:
        extra = "forbid"


class RemovalRequest(BaseModel):
    tool_name: str = Field(..., min_length=1, max_length=64)
    expected_catalog_digest: str = Field(..., min_length=64, max_length=64)
    idempotency_key: str = Field(..., min_length=1, max_length=200)

    class Config:
        extra = "forbid"


class RemovalAuthorityRequest(BaseModel):
    tool_name: str = Field(..., min_length=1, max_length=64)

    class Config:
        extra = "forbid"


class InternalConfirmRequest(BaseModel):
    change_set_id: str

    class Config:
        extra = "forbid"


class InternalStagedRequest(BaseModel):
    receipt: Dict[str, Any]

    class Config:
        extra = "forbid"


class InternalAuthorizePublishRequest(InternalStagedRequest):
    expected_main_sha: str


class ConfirmationLookupRequest(BaseModel):
    contract: str
    tenant_id: str
    change_set_id: str
    state: str
    base_commit: str
    staged_commit: str
    catalog_digest: str
    platform_release: str
    workspace_contract_digest: str
    idempotency_key: str

    class Config:
        extra = "forbid"


def _record_fields_error(exc: ToolRecordFieldError) -> JSONResponse:
    """422 for a malformed optional tool-record field, naming the field.

    The authoring API has a caller to tell, so it REJECTS rather than dropping;
    the fold-tier read path drops-with-a-warning instead (one bad tool must not
    break the catalog). Two paths, one validator.
    """
    return JSONResponse(status_code=422, content=with_envelope_fields({
        "tool": None,
        "code": None,
        "preview": exc.message,
        "source": "invalid_tool_record_field",
        "static_scan": [],
        "invalid_field": exc.field,
        "error": error_obj(ErrorCode.BAD_PARAMS, exc.message, retryable=False),
    }))


def _validated_record_fields(req: AuthorRequest) -> Dict[str, Any]:
    """The request's valid optional record fields, or raise ToolRecordFieldError."""
    return tool_record_fields.validate_optional_fields(
        {"icon": req.icon, "placement": req.placement, "graph_input": req.graph_input})


GRAPH_INPUT_UNSUPPORTED = "GRAPH_INPUT_UNSUPPORTED"


def _graph_input_unsupported_response() -> JSONResponse:
    """422 for graph_input on a path that cannot persist it on the record.

    The legacy direct harness registers from the description alone. Controlled
    R5 stores the declaration separately and verifies it at publication and load.
    """
    message = ("Graph-input authoring requires the templated path or controlled R5 "
               "customization; the tool was not created.")
    return JSONResponse(status_code=422, content=with_envelope_fields({
        "tool": None,
        "code": None,
        "preview": message,
        "source": "graph_input_unsupported",
        "static_scan": [],
        "invalid_field": "graph_input",
        "error_code": GRAPH_INPUT_UNSUPPORTED,
        "reason_code": GRAPH_INPUT_UNSUPPORTED,
        "error": error_obj(ErrorCode.BAD_PARAMS, message, retryable=False),
    }))


def _grant_required_response(tenant_id: str, harness_message: str | None) -> JSONResponse:
    """§16 grant-required envelope (HTTP 401). The token is NEVER involved here — this
    only signals that the tenant must 'sign in with Claude' before authoring."""
    msg = harness_message or (
        f"tenant {tenant_id!r} has no linked Claude grant — sign in with Claude to author tools."
    )
    body = with_envelope_fields({
        "tool": None,
        "code": None,
        "preview": "Sign in with Claude to author tools — this workspace has no linked Claude grant yet.",
        "source": "grant_required",
        "grant_required": True,
        "reason": GRANT_REQUIRED,
        "static_scan": [],
        # §10-valid error object (frozen enum) so strict §10 consumers see an error;
        # the frontend keys on the additive `grant_required` / `reason` fields.
        "error": error_obj(GRANT_REQUIRED, msg, retryable=False),
    })
    return JSONResponse(status_code=401, content=body)


def _author_timeout_s() -> float:
    """Return a bounded synchronous harness budget for compatibility authoring."""
    try:
        value = float(os.environ.get(
            "LEAF_AUTHOR_TIMEOUT_S", str(DEFAULT_AUTHOR_TIMEOUT_S)
        ))
    except ValueError:
        value = DEFAULT_AUTHOR_TIMEOUT_S
    if not 5 <= value <= 900:
        return DEFAULT_AUTHOR_TIMEOUT_S
    return value


def _harness_unavailable_response(*, timed_out: bool) -> JSONResponse:
    code = ErrorCode.TIMEOUT if timed_out else ErrorCode.BROKER_UNREACHABLE
    status = 504 if timed_out else 502
    message = (
        "tool authoring exceeded its configured time budget"
        if timed_out
        else "the tool-authoring harness did not return a usable result"
    )
    return JSONResponse(status_code=status, content=with_envelope_fields({
        "tool": None,
        "code": None,
        "preview": message,
        "source": "harness_unavailable",
        "static_scan": [],
        "error": error_obj(code, message, retryable=True),
    }))


def _legacy_author(req: AuthorRequest, tenant, *, budget_usd: Decimal | None = None,
                   credential_grant: Dict[str, Any] | None = None) -> Any:
    """Generate a tool package from a description, PERSIST its code to a real
    file, register it so it appears in /api/tools, and return
    {tool, code, preview} (contract section 4).

    A budgeted call forwards its cap (and the server-resolved turn grant) to the
    harness, never falls back to the templater on budget exhaustion, and reports
    the harness's author spend on every response it produces."""
    if budget_usd is None and credential_grant is None:
        return _legacy_author_body(req, tenant)
    reported_cost: list[float] = []
    result = _legacy_author_body(req, tenant, budget_usd=budget_usd,
                                 credential_grant=credential_grant,
                                 reported_cost=reported_cost)
    return _with_author_cost(result, reported_cost[0] if reported_cost else None)


def _with_author_cost(result: Any, author_cost: float | None) -> Any:
    if author_cost is None:
        return result
    if isinstance(result, JSONResponse):
        try:
            content = json.loads(result.body)
        except ValueError:
            return result
        if isinstance(content, dict):
            content["author_cost_usd"] = author_cost
            headers = {k: v for k, v in result.headers.items()
                       if k.lower() not in ("content-length", "content-type")}
            return JSONResponse(status_code=result.status_code, content=content,
                                headers=headers or None)
        return result
    if isinstance(result, dict):
        return {**result, "author_cost_usd": author_cost}
    return result


def _legacy_author_body(req: AuthorRequest, tenant, *, budget_usd: Decimal | None = None,
                        credential_grant: Dict[str, Any] | None = None,
                        reported_cost: list[float] | None = None) -> Any:
    if req.target in ("branch", "archicad", "revit"):
        return _customization_error(CustomizationServiceError(f"{req.target}_target_unavailable", 422))
    # ENTITLEMENT GATE (§17): the Build lane requires the tenant tier's `build` capability.
    # Enforced FIRST — before the harness delegation or the templater — so a plan without
    # Build cannot author tools via either path. Off-auth/demo tier grants build.
    tier = entitlements.resolve_tier(tenant)
    roles, elevated = entitlements.resolve_roles(tenant)
    try:
        allowed = entitlements.entitlements_for(tier, roles, elevated).get("build", False)
    except entitlements.EntitlementsError:
        return entitlements.policy_unavailable_response("build", tier)
    if not allowed:
        return entitlements.entitlement_denied_response("build", tier)

    use_llm = os.environ.get("LEAF_AUTHOR_LLM", "0") == "1"

    # Env-gated seam to the Agent SDK author harness (harness/ - HARNESS-CONTRACT.md).
    # When LEAF_AUTHOR_HARNESS_URL is set, authoring is delegated to the harness, which
    # registers the tool into the TENANT repo (registry.json) itself. Any harness
    # failure falls back to the local templater (noted in the preview).
    tool = None
    source = "template"
    _telemetry = None  # A1: real authoring telemetry from the harness (harness path only)
    harness_url = os.environ.get("LEAF_AUTHOR_HARNESS_URL", "").rstrip("/")
    harness_failure: Exception | None = None
    if harness_url:
        # Contract 6: forward the RESOLVED tenant so the harness resolves THAT tenant's
        # grant + repo (per-tenant author loop). The token is never sent by the app —
        # the harness owns the per-tenant grant store.
        resp = None
        try:
            import requests
            import broker_client
            resp = requests.post(f"{harness_url}/author",
                                 json={"description": req.description,
                                       "tenant_id": str(tenant),
                                       # Per-turn cap and server-resolved grant:
                                       # wire only, never logged.
                                       **({"budget_usd": float(budget_usd)}
                                          if budget_usd is not None else {}),
                                       **({"credential_grant": credential_grant}
                                          if credential_grant is not None else {})},
                                 headers=broker_client.harness_headers(),
                                 timeout=_author_timeout_s())
        except Exception as exc:
            harness_failure = exc
            # Type only: a harness exception message can carry a credential.
            _LOG.warning(
                "author_harness_unreachable: templated fallback, cause=%s",
                type(exc).__name__,
            )
        if resp is not None:
            try:
                jb = resp.json()
            except ValueError:
                jb = None
            if budget_usd is not None and reported_cost is not None and isinstance(jb, dict):
                spent = _finite_cost(jb.get("author_cost_usd"))
                if spent is None and isinstance(jb.get("telemetry"), dict):
                    spent = _finite_cost(jb["telemetry"].get("total_cost_usd"))
                if spent is not None:
                    reported_cost.append(spent)
            if budget_usd is not None and resp.status_code == 402:
                # Budget exhaustion is the answer, never a templated fallback.
                return _customization_error(
                    CustomizationServiceError("author_budget_exhausted", 402), route="author",
                )
            # Contract 3 / §16: a missing per-tenant grant is a DISTINCT outcome — the
            # user must sign in with Claude. Short-circuit to the GRANT_REQUIRED shape;
            # do NOT fall back to the templater (that would hide the real reason).
            if resp.status_code in (401, 403) and isinstance(jb, dict) and jb.get("grant_required"):
                harness_msg = (jb.get("error") or {}).get("message")
                return _grant_required_response(str(tenant), harness_msg)
            try:
                resp.raise_for_status()
                body = jb if jb is not None else resp.json()
                tool, code, preview = body["tool"], body["code"], body["preview"]
                _telemetry = body.get("telemetry")  # A1: forward real telemetry (was dropped)
                source = "harness"
            except Exception as exc:
                tool = None
                harness_failure = exc
                # Type only, for the same reason as above.
                _LOG.warning(
                    "author_harness_error: templated fallback, cause=%s",
                    type(exc).__name__,
                )
    if tool is None:
        if harness_url and os.environ.get(
            "LEAF_AUTHOR_TEMPLATE_FALLBACK", "1"
        ) != "1":
            try:
                import requests
                timed_out = isinstance(harness_failure, requests.Timeout)
            except ImportError:
                timed_out = False
            return _harness_unavailable_response(timed_out=timed_out)
        try:
            tool, code, preview = fb.author_tool(req.description)
        except fb.InvalidEdgeDistance as exc:
            return JSONResponse(status_code=422, content=with_envelope_fields({
                "error": error_obj("BAD_PARAMS", str(exc), retryable=False),
                "reason_code": "invalid_edge_distance",
            }))
        source = "template"
        if harness_url:
            preview = "[harness unreachable; templated fallback] " + preview
            # P2: the silent-degradation rate, previously invisible.
            _emit_author_event("author.fallback_served", tenant, {
                "reason": type(harness_failure).__name__ if harness_failure else "unknown"})
    if use_llm:
        # Real LLM authoring is optional and gated. No key wired here; we fall
        # back to templating and note it in the preview rather than fail.
        preview = "[LLM gate on, but no provider wired — templated] " + preview

    # advisory static scan (SPEC §10.2) — runs consistently for BOTH sources over the
    # tool's `code`; surfaced in provenance AND at the top level (Contract 3) + preview.
    findings = static_scan(code)
    tool.setdefault("provenance", {})["static_scan"] = findings
    if findings:
        preview = f"{preview}  [static-scan flags: {', '.join(findings)}]"

    # The record's own presentation + family, stamped BEFORE persistence so a
    # later rename keeps the family instead of silently falling to the default
    # ("custom") through capability_families.json's name map. Validated at the
    # route boundary; re-read here because that is where the record is written.
    record_fields = _validated_record_fields(req)
    if record_fields:
        tool.update(record_fields)
    stamped_family = tool_record_fields.family_id_for_persist(
        tool, catalog.family_for_persist(tool))
    if stamped_family:
        tool["family_id"] = stamped_family

    if source == "harness":
        # The harness already registered this tool into the TENANT repo (its build
        # route commits registry.json + tools/<name>/). It surfaces in /api/tools via
        # deps.all_tools()'s tenant-repo fold (Contract 2) — NOT the local authored
        # store. So we do NOT persist to server/authored/ or touch _AUTHORED here; the
        # returned tool keeps its tenant-repo-relative entry.
        pass
    else:
        # TEMPLATE path: PERSIST the authored file + point the registry entry at
        # it (the FILE is the tool). entry is stored relative to server/ so the
        # broker resolves it regardless of cwd. Register into our lane's store.
        #
        # TENANT ISOLATION: the file path AND the store key must both be
        # tenant-scoped. A flat authored/<name>.py let tenant B overwrite tenant
        # A's file, and a dedup keyed on name alone evicted A's catalog entry, so
        # B could hijack A's tool by name. Write under a per-tenant subdirectory
        # and dedup on (tenant_id, name) so each tenant's authored tools are
        # physically and logically their own.
        tenant_id = str(tenant)
        # Collision-resistant per-tenant directory. A lossy character-substitution
        # slug is NOT injective ("tenant.a" and "tenant_a" would collide onto one
        # directory and re-open the cross-tenant overwrite), so derive the
        # directory name from a SHA-256 of the exact tenant id: distinct ids map
        # to distinct directories, and the hex output is inherently path-safe
        # (accepted by the loader's _is_unsafe_ref, never '.'/'..').
        tenant_dir_name = hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()[:32]
        tenant_dir = AUTHORED_DIR / tenant_dir_name
        tenant_dir.mkdir(parents=True, exist_ok=True)
        # Provable barrier on the one path component derived from request
        # content: tools_fallback._slugify guarantees `[a-z0-9-]`, and this
        # literal fullmatch fails closed if that guarantee ever breaks.
        name_match = re.fullmatch(r"[a-z0-9][a-z0-9-]{0,127}", str(tool["name"]))
        if name_match is None:
            raise ValueError(f"authored tool name is not a safe slug: {tool['name']!r}")
        fname = f"{name_match.group(0)}.py"
        (tenant_dir / fname).write_text(code, encoding="utf-8")
        tool["entry"] = f"authored/{tenant_dir_name}/{fname}"
        # deps.all_tools() folds this global store last and only surfaces entries
        # whose tenant_id matches the requesting tenant. str(tenant) matches how
        # all_tools() is called by its consumers.
        tool["tenant_id"] = tenant_id
        deps._AUTHORED[:] = [
            t for t in deps._AUTHORED
            if not (t.get("tenant_id") == tenant_id and t.get("name") == tool["name"])
        ]
        deps._AUTHORED.append(tool)
        deps.save_authored_tools(deps._AUTHORED)

    return deps.tenant_echo(
        with_envelope_fields({"tool": tool, "code": code, "preview": preview,
                              "source": source, "static_scan": findings,
                              **({"telemetry": _telemetry} if _telemetry else {})}), tenant
    )


_CUSTOMIZATION_ERROR_MESSAGES = customization_service.CUSTOMIZATION_ERROR_MESSAGES


def _stage_authority_refusal_detail(
    authority_session_id: str | None, authority_turn_id: str | None,
) -> str:
    """Name which side of the authority contract refused, for the operator log.

    `stage_author_identity` answers only None, and the XOR case already 422s
    before it runs, so exactly two shapes reach the 409: no tuple at all (the
    caller never named a turn — a client that does not send the headers), or a
    full tuple the identity resolution rejected (turn missing, completed,
    superseded, stale, subject mismatch, or an unresolved back-edge binding).
    Splitting those two here needs no second lookup and cannot drift from the
    resolver. The value rides `CustomizationServiceError.detail`, which is
    log-only by contract (customization_service.py) and never serialized into
    a response — the tenant keeps seeing only the opaque reason code, so this
    adds no probing oracle. The 2026-08-18 staging acceptance failure printed
    `detail=-` and cost an hour of ALB-log forensics to learn it was the
    missing-tuple shape; this line answers that in one read.
    """
    if not authority_session_id and not authority_turn_id:
        return "missing_authority_tuple"
    return "authority_tuple_rejected"


def _subject_scoped_key(idempotency_key: str, tenant: Any) -> str:
    """Bind an authoring idempotency key to the subject that requested it.

    The harness derives its key from tenant, session, description and mode
    (converseLoop.ts) — never the user, because it cannot know one. Two members
    of a tenant sharing a session and asking for the same tool would therefore
    present the same key, and the store rejects a second author_subject under
    one key as a replay conflict (customization_store.py). Scoping the key here
    gives each subject its own change set instead of a collision.
    """
    subject = getattr(tenant, "subject", None)
    if not subject:
        return idempotency_key
    digest = hashlib.sha256(
        json.dumps([idempotency_key, str(subject)], separators=(",", ":")).encode()
    ).hexdigest()
    return f"{idempotency_key}:{digest[:32]}"


# Refusals a caller can drive at will, or that merely restate a fixed deployment
# posture (auth off, a rollout rung disabled). They are demoted so an unauthorized
# caller cannot write one WARNING per request.
#
# The list is an allowlist on purpose: everything absent from it warns, including a
# detail-free 503. Keying the level on whether a detail existed looked tidy and was
# wrong in the other direction — a missing harness URL, an absent customization
# secret, an unset DATABASE_URL and an invalid platform release all raise
# detail-free 503s, and those are exactly what an operator must see. Default to
# visible; demote only what is provably caller-driven.
_CALLER_DRIVEN_CODES = frozenset({
    "plan_required", "plan_binding_mismatch", "retry_target_invalid",
    "archicad_target_unavailable", "archicad_create_only", "invalid_tool_identity",
    "branch_version_revoked", "revit_target_unavailable", "revit_create_only",
    "revision_target_missing",
    # Fixed deployment posture. Monitor these as configuration, not once per public
    # request: auth being off, or a rollout rung being closed, does not vary by call.
    "customization_auth_required",
    "customization_stage_disabled",
    "customization_publish_disabled",
    "customization_rollback_disabled",
    # Credentials or identity the caller supplied.
    "tenant_identity_invalid",
    "approval_authority_denied",
    "dispatch_authority_denied",
    "idempotency_key_required",
    "tenant_role_denied",
    "builder_entitlement_missing",
    # Ordinary request outcomes: a malformed or unsupported request, a lifecycle
    # state the caller polls for, a target that is not eligible. All expected.
    "invalid_stage_request",
    "invalid_stage_source_request",
    "invalid_host_run_request",
    "invalid_aps_verify_request", "aps_verify_request_too_large",
    "aps_verify_rate_limited", "aps_verify_branch_only",
    "aps_verify_empty_plan", "no_source_dwg",
    "host_run_request_too_large",
    "host_run_package_unsupported",
    "invalid_ui_save_request",
    "ui_save_request_too_large",
    "ui_save_invalid",
    "ui_save_target_unsupported",
    "stale_parent",
    "invalid_publish_request",
    "invalid_publication_request",
    "inline_review_disabled",
    "approver_role_denied",
    "review_target_stale",
    "self_approval_not_allowed",
    "review_already_decided",
    "review_rate_limited",
    "stage_not_available",
    "stage_source_not_available",
    "publish_not_available",
    "publication_request_not_available",
    "publication_denial_not_available",
    "confirmation_not_available",
    "independent_approval_pending",
    "rollback_target_invalid",
    "staged_receipt_mismatch",
})

_APS_VERIFY_ERROR_MESSAGES = {
    "invalid_aps_verify_request": "The AutoCAD verification request is invalid.",
    "aps_verify_request_too_large": "The AutoCAD verification request is too large.",
    "aps_verify_rate_limited": "Too many AutoCAD verification requests. Try again shortly.",
    "aps_verify_branch_only": "AutoCAD verification requires a staged Branch tool.",
    "aps_verify_empty_plan": "The emulator produced no supported drawing changes to verify.",
    "no_source_dwg": "This drawing has no native DWG source; upload a DWG to verify in AutoCAD.",
    "aps_verify_broker_unavailable": "AutoCAD verification is temporarily unavailable.",
    "aps_unavailable": "AutoCAD verification is temporarily unavailable.",
    "aps_activity_not_ready": "The AutoCAD verification Activity is not ready.",
    "aps_workitem_failed": "AutoCAD could not complete verification.",
    "aps_verification_mismatch": "AutoCAD output did not match the requested changes.",
}

# Two codes cover opposite cases and split on status: the 4xx is the caller's, the
# 5xx is the deployment's or the trusted harness's.
_STATUS_SPLIT_CODES = frozenset({
    "tenant_identity_binding_unavailable",  # 403 caller binding, 503 authority down
    "invalid_staged_receipt",               # 422 caller receipt, 502 bad harness output
})


def _is_caller_driven(exc: CustomizationServiceError, *, from_authority: bool) -> bool:
    """Decide whether a refusal carries any per-request operator signal.

    Default is no: an unrecognised code warns, because the costly mistake is a
    silent deployment fault, not an extra log line. Integrity and trusted-harness
    failures are deliberately absent from the quiet set even when they answer 4xx.
    """
    if from_authority:
        # AuthorityError reason codes are per-caller authorization outcomes, and the
        # set is open (several are generated per field), so classify them by origin
        # rather than by enumerating names that will drift.
        return True
    if exc.code in _STATUS_SPLIT_CODES:
        return exc.status_code < 500
    return exc.code in _CALLER_DRIVEN_CODES


def _plan_refusal_ids(tenant, authority_session_id) -> tuple[str, str]:
    tenant_id = str(tenant) if tenant is not None else "none"
    project_id = "none"
    if authority_session_id:
        try:
            import session_store

            session = session_store.get_session(authority_session_id)
            if (session and session.get("tenant_id") == tenant_id
                    and isinstance(session.get("project_id"), str)):
                project_id = session["project_id"]
        except Exception:  # noqa: BLE001 - diagnostics must never break a refusal
            project_id = "unknown"

    def sanitized(value: str) -> str:
        return value if re.fullmatch(r"[A-Za-z0-9_.:@-]{1,128}", value) else "invalid"

    return sanitized(tenant_id), sanitized(project_id)


def _customization_error(
    exc: CustomizationServiceError, *, cause: BaseException | None = None,
    from_authority: bool = False,
    tenant: Any = None, authority_session_id: str | None = None,
    route: str | None = None,
) -> JSONResponse:
    """Answer with the opaque reason code, and record why in the log.

    The response deliberately tells a tenant nothing about the deployment, so
    this is the only place an operator learns the cause. `cause` is for the
    handlers that would otherwise discard an unexpected exception whole: pass it
    and only its exception type is logged.
    """
    diagnostic = CustomizationServiceError(
        exc.code, exc.status_code, diagnostic_code=exc.diagnostic_code,
        cause=cause,
    )
    exception_type = diagnostic.exception_type if cause is not None else exc.exception_type
    if isinstance(cause, ChangeSetNotFoundError):
        level = logging.DEBUG
        diagnostic = CustomizationServiceError(
            exc.code, exc.status_code, diagnostic_code="change_set_not_found", cause=cause,
        )
    elif cause is not None:
        level = logging.ERROR
        diagnostic = CustomizationServiceError(
            exc.code, exc.status_code,
            diagnostic_code="customization_unexpected_failure", cause=cause,
        )
    elif _is_caller_driven(exc, from_authority=from_authority):
        level = logging.DEBUG
    else:
        level = logging.WARNING
    if exc.code == "plan_required" and cause is None:
        # A build without an approved plan is the staging operator's signal;
        # INFO makes it visible and never pages.
        tenant_id, project_id = _plan_refusal_ids(tenant, authority_session_id)
        _LOG.log(
            logging.INFO,
            "customization_refused: code=plan_required detail=%s exception_type=%s tenant_id=%s project_id=%s",
            diagnostic.diagnostic_code, exception_type, tenant_id, project_id,
        )
    elif route is not None:
        _LOG.log(
            level, "customization_refused: code=%s detail=%s exception_type=%s route=%s",
            exc.code, diagnostic.diagnostic_code, exception_type,
            route if re.fullmatch(r"[A-Za-z0-9_./:-]{1,128}", route) else "invalid",
        )
    else:
        _LOG.log(
            level, "customization_refused: code=%s detail=%s exception_type=%s",
            exc.code, diagnostic.diagnostic_code, exception_type,
        )
    message = _CUSTOMIZATION_ERROR_MESSAGES.get(exc.code, _APS_VERIFY_ERROR_MESSAGES.get(
        exc.code, "Protected tool authoring could not complete. The approved request was not executed."))
    # The harness's own reason is tenant-safe by construction (pinned patterns or
    # shape-marked refusals only, CustomizationService._harness_job_failure).
    limit = {}
    harness_reason = getattr(exc, "harness_reason", None)
    if exc.code == "customization_author_job_failed" and isinstance(harness_reason, str) and harness_reason:
        limit = CustomizationService.provider_limit(harness_reason) or {}
        message = limit.get("message") or f"Build failed: {harness_reason[:300]}"
    retryable = exc.code in {"customization_stage_queue_full", "customization_stage_queue_unavailable",
                             "customization_tenant_repo_busy"}
    # Spend the harness reported before failing, so the turn meter keeps it.
    author_cost = _finite_cost(getattr(exc, "author_cost_usd", None))
    return JSONResponse(status_code=exc.status_code,
                        headers={"Retry-After": "60"} if retryable else None,
                        content=with_envelope_fields({
        "error": {**error_obj("BAD_PARAMS", message, retryable=retryable), **limit},
        "reason_code": exc.code,
        **({"harness_not_called": True} if exc.harness_not_called else {}),
        **({"failures": exc.failures} if exc.code in {
            "branch_package_invalid", "capability_not_allowed",
            "ui_save_invalid", "invalid_ui_save_request",
        } else {}),
        **({"author_cost_usd": author_cost} if author_cost is not None else {}),
        **({"change_set_id": exc.change_set_id, "poll_url": exc.poll_url}
           if isinstance(getattr(exc, "poll_url", None), str)
           and isinstance(getattr(exc, "change_set_id", None), str) else {}),
        **({"retry_now": True} if getattr(exc, "retry_now", False) is True else {}),
    }))


def _quota_exceeded_response(tenant_id: str,
                             exc: author_quota.AuthorQuotaExceeded) -> JSONResponse:
    """The 429 the daily authoring cap answers with, in the same wire shape the
    daily RUN quota already uses (only ``quota_kind`` differs).

    INFO, not WARNING and not DEBUG. A refusal is caller-driven and expected, so
    by the _is_caller_driven reasoning above it must not cost a WARNING each and
    must not page anyone. But DEBUG is where the other caller-driven refusals go
    precisely because they carry no signal, and this one does: it is the ONLY
    trace a refusal leaves. Deployments run at INFO, so a DEBUG line would keep
    the cap exactly as unobservable as it was — and "no quota events in the log
    group" would stay equally consistent with the cap never firing and with it
    refusing every attempt.

    Counter facts only: tenant, tier, limit, used and the UTC day the charge was
    keyed on. Never the description, the idempotency key, or anything else
    free-text from the request.
    """
    _LOG.info(
        "daily_author_quota_refused: tenant=%s tier=%s limit=%s used=%s day=%s",
        tenant_id, exc.tier, exc.limit, exc.used, exc.day,
    )
    usage = author_quota.usage_policy()
    body = usage.daily_author_envelope(tenant_id, exc.tier, exc.limit, exc.used)
    tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
    body["reset_at"] = f"{tomorrow.isoformat()}T00:00:00Z"
    body["degraded_mode"] = False  # the wire schema requires a boolean
    # Refused before any harness call: the turn meter must charge nothing for it.
    body["harness_not_called"] = True
    return JSONResponse(status_code=429, content=body)


def _quota_store_error(exc: author_quota.AuthorQuotaStoreError) -> JSONResponse:
    """A configured quota that cannot be evaluated REFUSES (503). Failing open
    would silently restore the unbounded state this gate exists to end. Type only
    in the log: a store error message can carry a connection string, and the code
    is absent from _CALLER_DRIVEN_CODES on purpose, so this warns."""
    error = CustomizationServiceError(
        "author_quota_unavailable", 503,
        diagnostic_code="author_quota_store_failed", cause=exc)
    error.harness_not_called = True
    return _customization_error(error)


def _legacy_quota_denied(tenant: Any) -> JSONResponse | None:
    """Charge one attempt for the LEGACY (auth-off) authoring path.

    The R5 lane charges inside ``CustomizationService.stage``, immediately before
    the harness call, so nothing it refuses first can spend a slot. The legacy
    path has no such chokepoint — it calls the harness directly from
    ``_legacy_author`` — so it is metered here, after its own gates.

    With auth off the tenant id is an unverified request header, not a principal:
    a caller can mint a new one per request and hand itself a fresh budget
    forever. Such a deployment has no authenticated identity to meter, so the
    whole open lane shares ONE anonymous budget.
    """
    tenant_id = ANONYMOUS_QUOTA_PRINCIPAL if not deps.auth_live() else str(tenant)
    try:
        tier = entitlements.resolve_tier(tenant)
    except Exception:  # noqa: BLE001 - the tier is display-only in this envelope
        tier = "unknown"
    # Do not spend a slot on a request the Build entitlement is about to refuse
    # inside _legacy_author. This is NOT a second gate — that one still runs and
    # is what denies — it only keeps a deterministic 403 from consuming the
    # budget. An unreadable policy charges anyway: on the money side the safe
    # direction is to count.
    try:
        roles, elevated = entitlements.resolve_roles(tenant)
        if not entitlements.entitlements_for(tier, roles, elevated).get("build", False):
            return None
    except entitlements.EntitlementsError:
        pass
    try:
        author_quota.enforce(tenant_id, tier)
    except author_quota.AuthorQuotaExceeded as exc:
        return _quota_exceeded_response(tenant_id, exc)
    except author_quota.AuthorQuotaStoreError as exc:
        return _quota_store_error(exc)
    return None


def _customization_gate(wave: int, tenant: Any) -> JSONResponse | None:
    """Reject unsafe or disabled lifecycle calls before opening SQLite."""
    if not deps.auth_live():
        error = CustomizationServiceError("customization_auth_required", 503)
        error.harness_not_called = True
        return _customization_error(error)
    tenant_id = str(tenant).strip()
    if not is_valid_tenant_id(tenant_id):
        return _customization_error(
            CustomizationServiceError("tenant_identity_invalid", 403)
        )
    if not customization_enabled(wave, tenant_id):
        code = (
            "customization_stage_disabled"
            if wave == 5
            else "customization_publish_disabled"
        )
        return _customization_error(CustomizationServiceError(code, 404))
    return None


def _emit_author_event(name: str, tenant, labels=None) -> None:
    """Best-effort author-lane product event (P2): Build is the
    differentiator, so its funnel (requested -> staged -> published) and its
    walls get identity-attached events. NEVER raises; never carries
    descriptions or code, only lengths/modes/reasons."""
    try:
        import telemetry_sink

        tid = str(tenant)
        telemetry_sink.emit(
            name,
            tenant_id=tid,
            tenant_kind="guest" if tid.startswith("guest-") else "account",
            session_id="server",
            labels=labels,
        )
    except Exception:  # noqa: BLE001 - telemetry never touches the author flow
        pass


@router.post("/api/author")
def author(req: AuthorRequest, tenant=Depends(deps.require_tenant),
           idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
           authority_session_id: str | None = Header(
               default=None, alias="X-Authority-Session-Id"),
           authority_turn_id: str | None = Header(
               default=None, alias="X-Authority-Turn-Id"),
           author_async: str | None = Header(default=None, alias="X-Author-Async"),
           author_poll_change_set: str | None = Header(
               default=None, alias="X-Author-Poll-Change-Set")) -> Dict[str, Any]:
    """Use the controlled R5 path only after that tenant's rollout is enabled.

    ``X-Author-Async: 1`` (the harness back-edge) runs a budgeted live-turn build
    off the request thread and answers 202 with a poll URL; re-sending the same
    request (with ``X-Author-Poll-Change-Set``) collects it. No request stays open
    for the author job, so the edge proxy never cuts one (2026-12-16 524).
    """
    authority_session_id = (
        authority_session_id if isinstance(authority_session_id, str) else None
    )
    authority_turn_id = (
        authority_turn_id if isinstance(authority_turn_id, str) else None
    )
    tenant_id = str(tenant).strip()
    turn_choice = turn_runner.turn_plan_choice(tenant_id, authority_session_id, authority_turn_id)
    plan_mode = agent_gate.author_plan_mode(tenant_id, authority_session_id, turn_choice)
    if not plan_mode and "description" not in req.model_fields_set:
        return _customization_error(
            CustomizationServiceError("description_required", 422), route="author",
        )
    if plan_mode and not (authority_session_id and authority_turn_id):
        return _customization_error(
            CustomizationServiceError("plan_required", 409),
            tenant=tenant, authority_session_id=authority_session_id, route="author",
        )
    if bool(authority_session_id) != bool(authority_turn_id):
        return _customization_error(
            CustomizationServiceError("invalid_stage_authority", 422), route="author",
        )
    # Never wider than the authority turn's durable budget (P4-S2c).
    effective_budget = _effective_author_budget(
        req.budget_usd, tenant_id, authority_session_id, authority_turn_id)
    local_refusal = _local_turn_author_refusal(tenant_id, authority_session_id, authority_turn_id)
    if local_refusal is not None:
        return local_refusal
    try:
        tool_record_fields.validate_optional_fields({"icon": req.icon, "placement": req.placement})
    except ToolRecordFieldError as exc:
        return _record_fields_error(exc)
    if not (isinstance(author_poll_change_set, str) and author_poll_change_set):
        _emit_author_event("author.requested", tenant, {
            "mode": req.mode, "desc_len": len(req.description or "")})
    if not deps.auth_live() and not customization_enabled(5, str(tenant).strip()):
        if req.target in ("branch", "archicad", "revit"):
            return _customization_error(
                CustomizationServiceError(f"{req.target}_target_unavailable", 422), route="author",
            )
        try:
            _validated_record_fields(req)
        except ToolRecordFieldError as exc:
            return _record_fields_error(exc)
        if req.graph_input is not None and os.environ.get("LEAF_AUTHOR_HARNESS_URL", "").rstrip("/"):
            return _graph_input_unsupported_response()
        # The legacy path also delegates to the authoring harness when
        # LEAF_AUTHOR_HARNESS_URL is set, so it is metered by the same cap.
        over_quota = _legacy_quota_denied(tenant)
        if over_quota is not None:
            return over_quota
        if effective_budget is None:
            return _legacy_author(req, tenant)
        return _legacy_author(
            req, tenant, budget_usd=effective_budget,
            credential_grant=_server_credential_grant(
                tenant_id, authority_session_id, authority_turn_id),
        )
    if not customization_enabled(5, str(tenant).strip()):
        denied = _customization_gate(5, tenant)
        if denied is not None:
            return denied
    # A harness back-edge call authenticates as a tenant and carries no user.
    # Resolve the author from the app's own record of the turn that authorized
    # it; a direct user call is returned unchanged and keeps its own subject.
    request_tenant = tenant
    tenant = deps.stage_author_identity(
        tenant, authority_session_id, authority_turn_id)
    if tenant is None:
        if plan_mode:
            return _customization_error(
                CustomizationServiceError("plan_required", 409),
                tenant=request_tenant, authority_session_id=authority_session_id, route="author",
            )
        return _customization_error(
            CustomizationServiceError(
                "stage_authority_invalid", 409,
                diagnostic_code=_stage_authority_refusal_detail(
                    authority_session_id, authority_turn_id),
            ), route="author",
        )
    denied = _customization_gate(5, tenant)
    if denied is not None:
        _emit_author_event("author.wall_hit", tenant, {"wall_kind": "entitlement"})
        return denied
    if not idempotency_key or not idempotency_key.strip():
        return _customization_error(
            CustomizationServiceError("idempotency_key_required", 422), route="author",
        )
    gated = _free_grant_author_gate(tenant, authority_session_id, authority_turn_id,
                                    effective_budget)
    if isinstance(gated, JSONResponse):
        return gated
    effective_budget = gated
    unbudgeted = _unbudgeted_usage_author_refusal(
        tenant, authority_session_id, authority_turn_id, effective_budget)
    if unbudgeted is not None:
        return unbudgeted
    try:
        service = CustomizationService.configured()
        if effective_budget is None:
            enqueue = getattr(service, "enqueue_stage", service.stage)
            budget_kwargs: Dict[str, Any] = {}
        else:
            # A budgeted build runs synchronously inside the active turn, never
            # through the async queue, so its spend settles before the turn does.
            enqueue = service.stage
            budget_kwargs = {
                "budget_usd": effective_budget,
                "credential_grant": _server_credential_grant(
                    tenant_id, authority_session_id, authority_turn_id),
            }
            if author_async == "1" and authority_session_id and authority_turn_id:
                budget_kwargs["live_turn_async"] = True
                if isinstance(author_poll_change_set, str) and author_poll_change_set:
                    budget_kwargs["poll_change_set_id"] = author_poll_change_set
        result = enqueue(
            tenant=tenant, description=req.description, mode=req.mode,
            idempotency_key=_subject_scoped_key(idempotency_key.strip(), tenant),
            **({"plan_confirmation_id": req.plan_confirmation_id,
                "retry_of_change_set_id": req.retry_of_change_set_id} if plan_mode else {}),
            **({
                "authority_session_id": authority_session_id,
                "authority_turn_id": authority_turn_id,
            } if authority_session_id and authority_turn_id else {}),
            **_stage_targets(req, plan_mode),
            **({"graph_input": req.graph_input} if req.graph_input is not None else {}),
            **budget_kwargs,
        )
        if result.get("contract") == "leaf.customization-stage-job.v1":
            return JSONResponse(status_code=202, content={**result, "guidance": AUTHOR_STATUS_GUIDANCE})
        return result
    # The daily authoring cap is charged inside stage(), immediately before the
    # harness call, so everything it refuses first costs nothing.
    except ToolRecordFieldError as exc:
        return _record_fields_error(exc)
    except author_quota.AuthorQuotaExceeded as exc:
        _emit_author_event("author.wall_hit", tenant, {"wall_kind": "daily_quota"})
        return _quota_exceeded_response(str(tenant), exc)
    except author_quota.AuthorQuotaStoreError as exc:
        return _quota_store_error(exc)
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            return _customization_error(
                CustomizationServiceError(exc.reason_code, 403),
                from_authority=True, route="author",
            )
        return _customization_error(
            exc, tenant=tenant, authority_session_id=authority_session_id, route="author",
        )
    except Exception as exc:
        return _customization_error(
            CustomizationServiceError("customization_stage_failed", 503),
            cause=exc, route="author",
        )


@router.post("/api/author/stage")
def stage(
    req: StageRequest,
    tenant=Depends(deps.require_tenant),
    authority_session_id: str | None = Header(
        default=None, alias="X-Authority-Session-Id"
    ),
    authority_turn_id: str | None = Header(
        default=None, alias="X-Authority-Turn-Id"
    ),
) -> Dict[str, Any]:
    authority_session_id = (
        authority_session_id if isinstance(authority_session_id, str) else None
    )
    authority_turn_id = (
        authority_turn_id if isinstance(authority_turn_id, str) else None
    )
    if bool(authority_session_id) != bool(authority_turn_id):
        return _customization_error(
            CustomizationServiceError("invalid_stage_authority", 422), route="author_stage",
        )
    # Same local-marker refusal as /api/author, before any gate, harness call or enqueue.
    local_refusal = _local_turn_author_refusal(
        str(tenant).strip(), authority_session_id, authority_turn_id)
    if local_refusal is not None:
        return local_refusal
    try:
        tool_record_fields.validate_optional_fields({"icon": req.icon, "placement": req.placement})
    except ToolRecordFieldError as exc:
        return _record_fields_error(exc)
    denied = _customization_gate(5, tenant)
    if denied is not None:
        return denied
    tenant = deps.stage_author_identity(
        tenant, authority_session_id, authority_turn_id
    )
    if tenant is None:
        return _customization_error(
            CustomizationServiceError(
                "stage_authority_invalid", 409,
                diagnostic_code=_stage_authority_refusal_detail(
                    authority_session_id, authority_turn_id),
            ), route="author_stage",
        )
    try:
        tenant_id = str(tenant).strip()
        # Never wider than the authority turn's durable budget (P4-S2c).
        effective_budget = _effective_author_budget(
            req.budget_usd, tenant_id, authority_session_id, authority_turn_id)
        gated = _free_grant_author_gate(tenant, authority_session_id, authority_turn_id,
                                        effective_budget)
        if isinstance(gated, JSONResponse):
            return gated
        effective_budget = gated
        service = CustomizationService.configured()
        if effective_budget is None:
            enqueue = getattr(service, "enqueue_stage", service.stage)
            budget_kwargs: Dict[str, Any] = {}
        else:
            # Synchronous inside the active turn, never the async queue.
            enqueue = service.stage
            budget_kwargs = {
                "budget_usd": effective_budget,
                "credential_grant": _server_credential_grant(
                    tenant_id, authority_session_id, authority_turn_id),
            }
        turn_choice = turn_runner.turn_plan_choice(tenant_id, authority_session_id, authority_turn_id)
        plan_mode = agent_gate.author_plan_mode(tenant_id, authority_session_id, turn_choice)
        result = enqueue(
            tenant=tenant, description=req.description, mode=req.mode, idempotency_key=req.idempotency_key,
            **({
                "authority_session_id": authority_session_id,
                "authority_turn_id": authority_turn_id,
            } if authority_session_id and authority_turn_id else {}),
            **_stage_targets(req, plan_mode),
            **({"graph_input": req.graph_input} if req.graph_input is not None else {}),
            **budget_kwargs,
        )
        if result.get("contract") == "leaf.customization-stage-job.v1":
            return JSONResponse(status_code=202, content=result)
        return result
    # Same cap as /api/author: both routes reach the harness through stage(),
    # which is where the charge lives, so neither can bypass it via the other.
    except ToolRecordFieldError as exc:
        return _record_fields_error(exc)
    except author_quota.AuthorQuotaExceeded as exc:
        return _quota_exceeded_response(str(tenant), exc)
    except author_quota.AuthorQuotaStoreError as exc:
        return _quota_store_error(exc)
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            return _customization_error(
                CustomizationServiceError(exc.reason_code, 403),
                from_authority=True, route="author_stage",
            )
        return _customization_error(
            exc, tenant=tenant, authority_session_id=authority_session_id, route="author_stage",
        )
    except Exception as exc:
        return _customization_error(
            CustomizationServiceError("customization_stage_failed", 503),
            cause=exc, route="author_stage",
        )


@router.post("/api/author/stage/recover")
def recover_stage(
    req: StageRecoveryRequest, tenant=Depends(deps.require_tenant),
    authority_session_id: str | None = Header(default=None, alias="X-Authority-Session-Id"),
    authority_turn_id: str | None = Header(default=None, alias="X-Authority-Turn-Id"),
) -> Dict[str, Any]:
    denied = _customization_gate(5, tenant)
    if denied is not None:
        return denied
    if (bool(req.idempotency_key) == bool(req.change_set_id)
            or (req.idempotency_key is not None and not req.idempotency_key.strip())
            or (req.change_set_id is not None and not re.fullmatch(
                r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", req.change_set_id))):
        return _customization_error(
            CustomizationServiceError("invalid_recovery_request", 422)
        )
    if ((req.retry and (req.change_set_id is None or req.expected_version is None or req.expected_attempt is None))
            or (not req.retry and (req.expected_version is not None or req.expected_attempt is not None))):
        return _customization_error(CustomizationServiceError("invalid_recovery_request", 422))
    try:
        service = CustomizationService.configured()
        if req.retry:
            outcome = service.retry_author_stage(
                tenant=tenant, change_set_id=req.change_set_id,
                expected_version=req.expected_version, expected_attempt=req.expected_attempt,
                authority_session_id=authority_session_id, authority_turn_id=authority_turn_id,
            )
        else:
            outcome = service.recover_stage(
                tenant=tenant, **({"change_set_id": req.change_set_id}
                                if req.change_set_id is not None
                                else {"idempotency_key": req.idempotency_key})
            )
    except author_quota.AuthorQuotaExceeded as exc:
        return _quota_exceeded_response(str(tenant), exc)
    except author_quota.AuthorQuotaStoreError as exc:
        return _quota_store_error(exc)
    except ToolRecordFieldError as exc:
        return _record_fields_error(exc)
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            return _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        return _customization_error(exc)
    except Exception as exc:
        return _customization_error(
            CustomizationServiceError("customization_stage_failed", 503), cause=exc
        )
    status_code = {"found": 200, "admission_pending": 202, "not_found": 404}[outcome["status"]]
    return JSONResponse(status_code=status_code, content=outcome)


@router.post("/api/author/stages/{change_set_id}/withdraw")
def withdraw_stage(change_set_id: str, tenant=Depends(deps.require_tenant)) -> Dict[str, Any]:
    try:
        if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", change_set_id):
            raise CustomizationServiceError("invalid_recovery_request", 422)
        binding = customization_service._binding(tenant)
        service = CustomizationService.configured()
        change = service.store.get_change_set(tenant_id=str(tenant), change_set_id=change_set_id)
        if change.author_subject != binding.subject:
            return _customization_error(CustomizationServiceError("change_set_not_found", 404))
        result = service.store.withdraw_stage(
            tenant_id=str(tenant), change_set_id=change_set_id,
            author_subject=binding.subject, now_ms=int(time.time() * 1000),
        )
        if result["withdrawn"]:
            if author_quota.refund_enabled():
                customization_service.refund_unstarted_build(str(tenant), change_set_id)
            try:
                change = service.store.get_change_set(tenant_id=str(tenant), change_set_id=change_set_id)
                customization_service.finish_stage_authority_for_change(change)
            except Exception:
                pass
        return {"contract": "leaf.customization-stage-withdraw.v1", **result}
    except ChangeSetNotFoundError:
        return _customization_error(CustomizationServiceError("change_set_not_found", 404))
    except CustomizationServiceError as exc:
        return _customization_error(exc)
    except Exception as exc:
        return _customization_error(CustomizationServiceError("customization_stage_failed", 503), cause=exc)


_DELETE_REFUSALS = {
    "tool_published": 409, "tool_publication_pending": 409,
    "tool_build_in_progress": 409, "tool_not_deletable": 409, "tool_in_use": 409,
}


@router.post("/api/author/stages/{change_set_id}/delete")
def delete_stage(change_set_id: str, tenant=Depends(deps.require_tenant)) -> Dict[str, Any]:
    """Delete a built, unpublished tool: owner or editor of this tenant only, idempotent.

    Soft delete (terminal state plus an audited tombstone); published tools, tools on
    their way to publication and builds a project plugin version still records refuse.
    """
    try:
        if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", change_set_id):
            raise CustomizationServiceError("invalid_recovery_request", 422)
        binding = customization_service._binding(tenant)
        if binding.role not in {"owner", "editor"}:
            raise CustomizationServiceError("tenant_role_denied", 403)
        if not _admit_review_call(binding.subject):
            raise CustomizationServiceError("review_rate_limited", 429)
        service = CustomizationService.configured()
        result = service.store.delete_staged(
            tenant_id=str(tenant), change_set_id=change_set_id,
            actor_subject=binding.subject, actor_role=binding.role,
        )
        if not result["deleted"]:
            reason = result["reason"]
            raise CustomizationServiceError(reason, _DELETE_REFUSALS.get(reason, 409))
        if not result["already"]:
            _emit_author_event("author.tool_deleted", tenant, {"change_set_id": change_set_id})
        return {"contract": "leaf.customization-stage-delete.v1", "change_set_id": change_set_id,
                "deleted": True, "already_deleted": result["already"]}
    except ChangeSetNotFoundError:
        return _customization_error(CustomizationServiceError("change_set_not_found", 404))
    except CustomizationServiceError as exc:
        return _customization_error(exc)
    except Exception as exc:
        return _customization_error(CustomizationServiceError("customization_stage_failed", 503), cause=exc)


@router.get("/api/author/stages/{change_set_id}")
def stage_status_route(
    change_set_id: str, request: Request, tenant=Depends(deps.require_tenant)
) -> Dict[str, Any]:
    """Serve stage status or the requested staged artifact."""
    if "view" not in request.query_params:
        return stage_status(change_set_id, tenant=tenant)
    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    try:
        denied = _customization_gate(5, tenant)
        if denied is not None:
            denied.headers.update(headers)
            return denied
        view = request.query_params.get("view")
        if (len(request.scope.get("query_string", b"")) > 1024
                or view not in ("source", "package")
                or request.query_params.multi_items() != [("view", view)]):
            raise CustomizationServiceError("invalid_stage_source_request", 422)
        package = view == "package"
        data, binding = CustomizationService.configured().stage_source(
            tenant=tenant, change_set_id=change_set_id, admit_review_call=_admit_review_call,
            **({"package": True} if package else {}))
        return Response(data, media_type="application/zip" if package else "application/octet-stream",
                        headers={**binding, **headers})
    except ChangeSetNotFoundError:
        response = _customization_error(CustomizationServiceError("stage_source_not_available", 404))
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            response = _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        else:
            response = _customization_error(exc)
    except Exception as exc:
        response = _customization_error(CustomizationServiceError("stage_source_failed", 503), cause=exc)
    response.headers.update(headers)
    return response


# args stay <= 16 KiB and drawing_seed <= 448 KiB (checked again in host_test_run); the
# body cap leaves room for both plus framing.
HOST_RUN_MAX_BODY_BYTES = 512 * 1024
UI_SAVE_MAX_BODY_BYTES = 320 * 1024
_HOST_RUN_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
APS_VERIFY_MAX_BODY_BYTES = 1024 * 1024
_aps_verify_calls: OrderedDict[str, deque[float]] = OrderedDict()
_aps_verify_calls_lock = threading.Lock()


def _admit_aps_verify_call(subject: str) -> bool:
    with _aps_verify_calls_lock:
        now = time.monotonic()
        if subject not in _aps_verify_calls and len(_aps_verify_calls) >= 10_000:
            _aps_verify_calls.popitem(last=False)
        calls = _aps_verify_calls.setdefault(subject, deque())
        while calls and calls[0] <= now - 60:
            calls.popleft()
        if len(calls) >= 5:
            return False
        calls.append(now)
        return True


def _aps_verify_body(raw: bytes) -> dict[str, Any]:
    def no_constants(_: str) -> Any:
        raise ValueError("non-finite number")
    try:
        body = json.loads(raw.decode("utf-8"), parse_constant=no_constants)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise CustomizationServiceError("invalid_aps_verify_request", 422) from exc
    if not isinstance(body, dict) or not set(body) <= {"drawing_id", "source_version_id", "plan_lines", "deltas"}:
        raise CustomizationServiceError("invalid_aps_verify_request", 422)
    drawing_id = body.get("drawing_id")
    version = body.get("source_version_id")
    if not isinstance(drawing_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", drawing_id):
        raise CustomizationServiceError("invalid_aps_verify_request", 422)
    if version is not None and not ((type(version) is int and version >= 1) or
            (isinstance(version, str) and (version in {"head", "latest"} or
            re.fullmatch(r"[1-9][0-9]{0,8}", version)))):
        raise CustomizationServiceError("invalid_aps_verify_request", 422)
    if "plan_lines" not in body and "deltas" not in body:
        raise CustomizationServiceError("invalid_aps_verify_request", 422)
    if "plan_lines" in body and (not isinstance(body["plan_lines"], list) or
            any(not isinstance(line, str) for line in body["plan_lines"])):
        raise CustomizationServiceError("invalid_aps_verify_request", 422)
    deltas = body.get("deltas")
    if "deltas" in body and not (isinstance(deltas, dict) or
            (isinstance(deltas, list) and all(isinstance(item, dict) for item in deltas))):
        raise CustomizationServiceError("invalid_aps_verify_request", 422)
    if any(field in delta and not isinstance(delta[field], list)
           for delta in ([deltas] if isinstance(deltas, dict) else deltas or [])
           for field in ("created", "updated", "erased")):
        raise CustomizationServiceError("invalid_aps_verify_request", 422)
    return body


@router.post("/api/author/stages/{change_set_id}/aps-verify")
async def stage_aps_verify(change_set_id: str, request: Request,
                           tenant=Depends(deps.require_tenant)) -> Response:
    unsupported_ops: list[str] = []
    try:
        try:
            UUID(change_set_id)
        except (TypeError, ValueError):
            raise CustomizationServiceError("invalid_aps_verify_request", 422)
        denied = _customization_gate(5, tenant)
        if denied is not None:
            denied.headers.update(_HOST_RUN_HEADERS)
            return denied
        length = request.headers.get("content-length")
        if length is not None and (not re.fullmatch(r"[0-9]{1,12}", length) or int(length) > APS_VERIFY_MAX_BODY_BYTES):
            raise CustomizationServiceError("aps_verify_request_too_large", 413)
        chunks: list[bytes] = []
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > APS_VERIFY_MAX_BODY_BYTES:
                raise CustomizationServiceError("aps_verify_request_too_large", 413)
            chunks.append(chunk)
        body = _aps_verify_body(b"".join(chunks))
        subject = getattr(tenant, "subject", None)
        if subject and not _admit_aps_verify_call(subject):
            raise CustomizationServiceError("aps_verify_rate_limited", 429)
        manifest = await run_in_threadpool(
            CustomizationService.configured().stage_manifest,
            tenant=tenant, change_set_id=change_set_id, admit_review_call=lambda _: True)
        if manifest.get("target") != "branch":
            raise CustomizationServiceError("aps_verify_branch_only", 422)
        lines: list[str] = []
        if body.get("deltas") is not None:
            try:
                converted, unsupported_ops = plan_export.emulated_deltas_to_plan(body["deltas"])
            except (ValueError, TypeError) as exc:
                raise CustomizationServiceError("invalid_aps_verify_request", 422) from exc
            # Fail closed: one unconvertible element refuses the whole request, so a
            # partial plan can never come back ok:true. Nothing reaches the broker.
            if unsupported_ops:
                return JSONResponse(with_envelope_fields({
                    "ok": False, "error": "unsupported_delta", "reason_code": "unsupported_delta",
                    "message": "Some emulator changes cannot be verified in AutoCAD; nothing was submitted.",
                    "elements": list(unsupported_ops), "unsupported_ops": list(unsupported_ops)}),
                    status_code=422, headers=_HOST_RUN_HEADERS)
            if converted:
                lines.extend(converted.splitlines())
        if body.get("plan_lines") is not None:
            lines.extend(body["plan_lines"])
        if not lines:
            raise CustomizationServiceError("aps_verify_empty_plan", 422)
        try:
            canonical_lines, _, _, _ = plan_export.validate_plan_lines(lines)
        except ValueError as exc:
            raise CustomizationServiceError("invalid_aps_verify_request", 422) from exc
        try:
            broker_body, status = await run_in_threadpool(
                broker_client.aps_verify_via_broker, tenant_id=str(tenant),
                drawing_id=body["drawing_id"], source_version_id=body.get("source_version_id"),
                plan_lines=canonical_lines, change_set_id=change_set_id,
                tool_name=manifest.get("name"))
        except broker_client.BrokerUnreachable as exc:
            raise CustomizationServiceError("aps_verify_broker_unavailable", 502) from exc
        if status != 200 or not isinstance(broker_body, dict) or not broker_body.get("ok"):
            reason = (broker_body.get("reason_code") or (broker_body.get("error") or {}).get("reason_code") or "aps_verify_failed") if isinstance(broker_body, dict) else "aps_verify_failed"
            response = _customization_error(CustomizationServiceError(reason, status if 400 <= status <= 599 else 502))
            response_body = json.loads(response.body)
            response_body["unsupported_ops"] = unsupported_ops
            return JSONResponse(response_body, status_code=response.status_code, headers=_HOST_RUN_HEADERS)
        result = broker_body.get("result") or {}
        return JSONResponse({"ok": True, "change_set_id": change_set_id,
                             "tool": manifest.get("name"), **result,
                             "unsupported_ops": unsupported_ops}, headers=_HOST_RUN_HEADERS)
    except ChangeSetNotFoundError:
        response = _customization_error(CustomizationServiceError("stage_source_not_available", 404))
    except (CustomizationServiceError, AuthorityError) as exc:
        response = _customization_error(CustomizationServiceError(exc.reason_code, 403), from_authority=True) if isinstance(exc, AuthorityError) else _customization_error(exc, route="aps_verify")
    except Exception as exc:
        response = _customization_error(CustomizationServiceError("aps_verify_failed", 503), cause=exc)
    response.headers.update(_HOST_RUN_HEADERS)
    if unsupported_ops or (response.status_code == 422 and json.loads(response.body).get("reason_code") == "aps_verify_empty_plan"):
        response_body = json.loads(response.body)
        response_body["unsupported_ops"] = unsupported_ops
        return JSONResponse(response_body, status_code=response.status_code, headers=_HOST_RUN_HEADERS)
    return response


def _host_run_body(raw: bytes) -> tuple[dict[str, Any], float, dict[str, Any] | None]:
    """Parse the leaf.host-run/v1 section-3 body; fails closed on anything but the frozen shape."""
    def no_constants(_: str) -> Any:
        raise ValueError("non-finite number")

    try:
        body = json.loads(raw.decode("utf-8"), parse_constant=no_constants) if raw else {}
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise CustomizationServiceError("invalid_host_run_request", 422) from exc
    if not isinstance(body, dict) or not set(body) <= {"args", "units_per_m", "drawing_seed"}:
        raise CustomizationServiceError("invalid_host_run_request", 422)
    args = body.get("args", {})
    units = body.get("units_per_m", 1)
    seed = body.get("drawing_seed")
    if (not isinstance(args, dict) or type(units) not in (int, float)
            or not 0 < units <= customization_service.HOST_RUN_MAX_UNITS_PER_M
            or ("drawing_seed" in body and not isinstance(seed, dict))):
        raise CustomizationServiceError("invalid_host_run_request", 422)
    return args, float(units), seed


@router.post("/api/author/stages/{change_set_id}/test-run")
async def stage_test_run(
    change_set_id: str, request: Request, tenant=Depends(deps.require_tenant),
) -> Response:
    """Run a staged Archicad package in Studio's host emulator; answer a Studio tool envelope."""
    try:
        if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", change_set_id):
            raise CustomizationServiceError("invalid_host_run_request", 422)
        denied = _customization_gate(5, tenant)
        if denied is not None:
            denied.headers.update(_HOST_RUN_HEADERS)
            return denied
        length = request.headers.get("content-length")
        if length is not None and (not re.fullmatch(r"[0-9]{1,12}", length)
                                   or int(length) > HOST_RUN_MAX_BODY_BYTES):
            raise CustomizationServiceError("host_run_request_too_large", 413)
        chunks: list[bytes] = []
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > HOST_RUN_MAX_BODY_BYTES:
                raise CustomizationServiceError("host_run_request_too_large", 413)
            chunks.append(chunk)
        args, units_per_m, drawing_seed = _host_run_body(b"".join(chunks))
        subject = getattr(tenant, "subject", None)
        if subject and not _admit_review_call(subject):
            raise CustomizationServiceError("review_rate_limited", 429)
        envelope = await run_in_threadpool(
            CustomizationService.configured().host_test_run,
            tenant=tenant, change_set_id=change_set_id, args=args, units_per_m=units_per_m,
            # The route already spent this call's review token above.
            admit_review_call=lambda _: True,
            **({} if drawing_seed is None else {"drawing_seed": drawing_seed}),
        )
        return JSONResponse(envelope, headers=_HOST_RUN_HEADERS)
    except ChangeSetNotFoundError:
        response = _customization_error(CustomizationServiceError("stage_source_not_available", 404))
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            response = _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        else:
            response = _customization_error(exc, route="host_test_run")
    except Exception as exc:
        response = _customization_error(CustomizationServiceError("host_run_failed", 503), cause=exc)
    response.headers.update(_HOST_RUN_HEADERS)
    return response


@router.get("/api/author/stages/{change_set_id}/manifest")
def stage_manifest_route(change_set_id: str, tenant=Depends(deps.require_tenant)) -> Response:
    """The staged package's parsed tool.json (Studio Test tool palette).

    Same eligibility and review-call accounting as ``?view=package``: no new read surface.
    """
    try:
        if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", change_set_id):
            raise CustomizationServiceError("invalid_stage_source_request", 422)
        denied = _customization_gate(5, tenant)
        if denied is not None:
            denied.headers.update(_HOST_RUN_HEADERS)
            return denied
        manifest = CustomizationService.configured().stage_manifest(
            tenant=tenant, change_set_id=change_set_id, admit_review_call=_admit_review_call,
        )
        return JSONResponse(manifest, headers=_HOST_RUN_HEADERS)
    except ChangeSetNotFoundError:
        response = _customization_error(CustomizationServiceError("stage_source_not_available", 404))
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            response = _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        else:
            response = _customization_error(exc)
    except Exception as exc:
        response = _customization_error(CustomizationServiceError("stage_source_failed", 503), cause=exc)
    response.headers.update(_HOST_RUN_HEADERS)
    return response


@router.post("/api/author/stages/{change_set_id}/ui-save")
async def stage_ui_save_route(
    change_set_id: str,
    request: Request,
    tenant=Depends(deps.require_tenant),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Response:
    """Save presentation-only tool.json edits as a new staged version without calling any model."""
    try:
        if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", change_set_id):
            raise CustomizationServiceError(
                "invalid_ui_save_request", 422,
                failures=[{"rule": "invalid_field", "path": "change_set_id", "message": "change_set_id must be a UUID"}],
            )
        canonical_parent_id = str(UUID(change_set_id))
        denied = _customization_gate(5, tenant)
        if denied is not None:
            denied.headers.update(_HOST_RUN_HEADERS)
            return denied
        length = request.headers.get("content-length")
        if length is not None and (
            not re.fullmatch(r"[0-9]{1,12}", length) or int(length) > UI_SAVE_MAX_BODY_BYTES
        ):
            raise CustomizationServiceError("ui_save_request_too_large", 413)
        chunks: list[bytes] = []
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > UI_SAVE_MAX_BODY_BYTES:
                raise CustomizationServiceError("ui_save_request_too_large", 413)
            chunks.append(chunk)
        raw = b"".join(chunks)
        try:
            parsed = ui_save_validate.parse_ui_save_request(raw)
        except ui_save_validate.UiSaveValidationError as exc:
            raise CustomizationServiceError("invalid_ui_save_request", 422, failures=exc.failures) from exc
        header_idem: str | None = None
        if isinstance(idempotency_key, str):
            stripped = idempotency_key.strip()
            if not stripped or len(idempotency_key) > 128:
                raise CustomizationServiceError(
                    "invalid_ui_save_request", 422,
                    failures=[{"rule": "invalid_field", "path": "Idempotency-Key",
                               "message": "Idempotency-Key must be 1..128 characters"}],
                )
            header_idem = stripped
        body_idem = parsed["idempotency_key"]
        if header_idem is not None and body_idem is not None and header_idem != body_idem:
            raise CustomizationServiceError(
                "invalid_ui_save_request", 422,
                failures=[{"rule": "invalid_field", "path": "idempotency_key",
                           "message": "Idempotency-Key header and body idempotency_key must match"}],
            )
        effective_idem = body_idem if body_idem is not None else header_idem
        result, created = await run_in_threadpool(
            CustomizationService.configured().ui_save_stage,
            tenant=tenant,
            parent_change_set_id=canonical_parent_id,
            tool_json=parsed["tool_json"],
            expected_parent_commit=parsed["expected_parent_commit"],
            expected_parent_version=parsed["expected_parent_version"],
            idempotency_key=effective_idem,
            admit_review_call=_admit_review_call,
        )
        if created:
            _emit_author_event("author.ui_saved", tenant, {"target": result["target"]})
        return JSONResponse(result, status_code=201 if created else 200, headers=_HOST_RUN_HEADERS)
    except ChangeSetNotFoundError:
        response = _customization_error(CustomizationServiceError("stage_not_available", 404), route="ui_save")
    except ChangeSetConflictError:
        response = _customization_error(CustomizationServiceError("stale_parent", 409), route="ui_save")
    except IdempotencyReplayError:
        response = _customization_error(CustomizationServiceError("idempotency_replay", 409), route="ui_save")
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            response = _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True, route="ui_save",
            )
        else:
            response = _customization_error(exc, route="ui_save")
    except Exception as exc:
        response = _customization_error(
            CustomizationServiceError("customization_stage_failed", 503), cause=exc, route="ui_save",
        )
    response.headers.update(_HOST_RUN_HEADERS)
    return response


def stage_status(change_set_id: str, tenant) -> Dict[str, Any]:
    """Plain call (also used by campaign_acquisition_service): the stage status read model."""
    denied = _customization_gate(5, tenant)
    if denied is not None:
        return denied
    try:
        return CustomizationService.configured().stage_status(
            tenant=tenant, change_set_id=change_set_id
        )
    except ChangeSetNotFoundError:
        return _customization_error(
            CustomizationServiceError("stage_not_available", 404)
        )
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            return _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        return _customization_error(exc)
    except Exception as exc:
        return _customization_error(
            CustomizationServiceError("customization_stage_failed", 503), cause=exc
        )


@router.post("/api/author/register")
def register(req: RegisterRequest, tenant=Depends(deps.require_tenant)) -> Dict[str, Any]:
    denied = _customization_gate(6, tenant)
    if denied is not None:
        return denied
    try:
        result = CustomizationService.configured().publish(
            tenant=tenant,
            request=PublishRequest(req.change_set_id, req.staged_commit, req.catalog_digest,
                                   req.platform_release, req.workspace_contract_digest),
            confirmation_id=req.confirmation_id, idempotency_key=req.idempotency_key,
        )
        # P2 KEY milestone: a user-made tool exists. Emitted only on the
        # service's successful return; every refusal raises past this line.
        _emit_author_event("author.published", tenant, {
            "change_set_id": req.change_set_id})
        return result
    except (CustomizationServiceError, AuthorityError, ValueError) as exc:
        if isinstance(exc, CustomizationServiceError):
            return _customization_error(exc)
        if isinstance(exc, AuthorityError):
            return _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        return _customization_error(CustomizationServiceError("invalid_publish_request", 422))


_review_calls: OrderedDict[str, deque[float]] = OrderedDict()
_review_calls_lock = threading.Lock()


class BranchRevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: StrictStr = Field(min_length=1, max_length=200)


class BranchPinRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: StrictStr = Field(min_length=5, max_length=tenant_catalog.PIN_LIMIT)


@router.get("/api/author/branch-tools")
def branch_tools(target: str | None = None, tenant=Depends(deps.require_active_tenant)) -> Response:
    if not customization_flags.plugin_builder_enabled(str(tenant)):
        return JSONResponse({"detail": "tool_not_published"}, status_code=404,
                            headers={"Cache-Control": "no-store"})
    if target is None or target == "all":
        effective_target = None
    elif target in tenant_catalog.VALID_TARGETS:
        effective_target = target
    else:
        return JSONResponse({"detail": "invalid_target"}, status_code=400,
                            headers={"Cache-Control": "no-store"})
    return JSONResponse({"tools": tenant_catalog.list_versions(
        os.environ["LEAF_TENANT_TOOLS_DIR"], str(tenant), include_revoked=True,
        target=effective_target)},
        headers={"Cache-Control": "no-store"})


@router.post("/api/author/branch-tools/{name}/{version}/revoke")
def revoke_branch_tool(name: str, version: str, req: BranchRevokeRequest,
                       tenant=Depends(deps.require_active_tenant)) -> Response:
    if not customization_flags.plugin_builder_enabled(str(tenant)):
        return JSONResponse({"detail": "tool_not_published"}, status_code=404,
                            headers={"Cache-Control": "no-store"})
    try:
        binding = customization_service._binding(tenant)
        if binding.role not in {"owner", "editor"}:
            raise CustomizationServiceError("tenant_role_denied", 403)
        if not _admit_review_call(binding.subject):
            raise CustomizationServiceError("review_rate_limited", 429)
        root = os.environ["LEAF_TENANT_TOOLS_DIR"]
        # Resolve only this tenant's version before contacting the signer.
        try:
            tenant_publish.read_publication(root, str(tenant), name, version)
        except tenant_publish.TenantPublishError:
            return JSONResponse({"detail": "tool_not_published"}, status_code=404,
                                headers={"Cache-Control": "no-store"})
        result = tenant_publish.revoke_tenant_tool(
            root, str(tenant), name, version, req.reason,
            online_signer.configured_signer(), datetime.now(timezone.utc))
        return JSONResponse({"name": name, "version": version,
                             "package_digest": result.package_digest, "revoked": True},
                            headers={"Cache-Control": "no-store"})
    except CustomizationServiceError as exc:
        return _customization_error(exc)
    except tenant_publish.TenantPublishError as exc:
        return _customization_error(CustomizationServiceError(exc.code, exc.status_code))
    except online_signer.SignerUnavailable:
        return _customization_error(CustomizationServiceError("signer_unavailable", 503))
    except (tenant_catalog.TenantCatalogError, OSError):
        return _customization_error(CustomizationServiceError("tenant_catalog_unavailable", 503))


def _branch_management_gate(tenant) -> JSONResponse | None:
    if not customization_flags.plugin_builder_enabled(str(tenant)):
        return JSONResponse({"detail": "tool_not_published"}, status_code=404,
                            headers={"Cache-Control": "no-store"})
    binding = customization_service._binding(tenant)
    if binding.role not in {"owner", "editor"}:
        return _customization_error(CustomizationServiceError("tenant_role_denied", 403))
    if not _admit_review_call(binding.subject):
        return _customization_error(CustomizationServiceError("review_rate_limited", 429))
    return None


@router.put("/api/author/branch-tools/{name}/pin")
def pin_branch_tool(name: str, req: BranchPinRequest,
                    tenant=Depends(deps.require_active_tenant)) -> Response:
    try:
        denied = _branch_management_gate(tenant)
        if denied is not None:
            return denied
        if not tool_envelopes.valid_identity(name, req.version):
            return _customization_error(CustomizationServiceError("invalid_tool_identity", 422))
        result = tenant_catalog.set_pin(os.environ["LEAF_TENANT_TOOLS_DIR"], str(tenant), name, req.version)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except CustomizationServiceError as exc:
        return _customization_error(exc)
    except tenant_catalog.TenantCatalogError as exc:
        if exc.code == "invalid_identity":
            return _customization_error(CustomizationServiceError("invalid_tool_identity", 422))
        if exc.code == "version_not_found":
            return JSONResponse({"detail": "tool_not_published"}, status_code=404,
                                headers={"Cache-Control": "no-store"})
        if exc.code == "version_revoked":
            return _customization_error(CustomizationServiceError("branch_version_revoked", 409))
        return _customization_error(CustomizationServiceError("tenant_catalog_unavailable", 503))
    except OSError:
        return _customization_error(CustomizationServiceError("tenant_catalog_unavailable", 503))


@router.delete("/api/author/branch-tools/{name}/pin")
def unpin_branch_tool(name: str, target: str | None = None,
                      tenant=Depends(deps.require_active_tenant)) -> Response:
    try:
        denied = _branch_management_gate(tenant)
        if denied is not None:
            return denied
        if not tool_envelopes.valid_identity(name, "0.0.0"):
            return JSONResponse({"detail": "tool_not_published"}, status_code=404,
                                headers={"Cache-Control": "no-store"})
        # No target (or "all") clears every target's pin; a named target clears only its own.
        if target == "all":
            target = None
        if target is not None and target not in tenant_catalog.VALID_TARGETS:
            return JSONResponse({"detail": "invalid_target"}, status_code=400,
                                headers={"Cache-Control": "no-store"})
        cleared = tenant_catalog.clear_pin(os.environ["LEAF_TENANT_TOOLS_DIR"], str(tenant), name, target)
        return JSONResponse({"name": name, "pinned": False, "cleared": cleared},
                            headers={"Cache-Control": "no-store"})
    except CustomizationServiceError as exc:
        return _customization_error(exc)
    except (tenant_catalog.TenantCatalogError, OSError):
        return _customization_error(CustomizationServiceError("tenant_catalog_unavailable", 503))


def _admit_review_call(subject: str) -> bool:
    # Each of the subject's 30 tokens returns one minute after use.
    with _review_calls_lock:
        now = time.monotonic()
        if subject not in _review_calls and len(_review_calls) >= 10_000:
            _review_calls.popitem(last=False)
        calls = _review_calls.setdefault(subject, deque())
        while calls and calls[0] <= now - 60:
            calls.popleft()
        if len(calls) >= 30:
            return False
        calls.append(now)
        return True


def _review_gate(tenant: Any) -> JSONResponse | None:
    denied = _customization_gate(6, tenant)
    if denied is not None:
        return denied
    if not customization_flags.inline_review_enabled(str(tenant)):
        return _customization_error(CustomizationServiceError("inline_review_disabled", 404))
    return None


@router.post("/api/author/reviews")
def decide_review(req: ReviewRequest, tenant=Depends(deps.require_tenant)) -> Dict[str, Any]:
    denied = _review_gate(tenant)
    if denied is not None:
        return denied
    subject = getattr(tenant, "subject", None)
    if subject and not _admit_review_call(subject):
        return _customization_error(CustomizationServiceError("review_rate_limited", 429))
    try:
        return CustomizationService.configured().decide_review(
            tenant=tenant, change_set_id=str(req.change_set_id), staged_commit=req.staged_commit,
            catalog_digest=req.catalog_digest, decision=req.decision, comment=req.comment,
        )
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            return _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        return _customization_error(exc)
    except (ChangeSetConflictError, IdempotencyReplayError):
        return _customization_error(CustomizationServiceError("review_target_stale", 409))
    except Exception as exc:
        return _customization_error(CustomizationServiceError("customization_review_failed", 503), cause=exc)


@router.get("/api/author/inline-authoring")
def inline_authoring_flags(tenant=Depends(deps.require_tenant)) -> dict[str, bool]:
    return {
        "plan_mode": customization_flags.plan_mode_enabled(tenant),
        "inline_review": customization_flags.inline_review_enabled(tenant),
        "self_approval": customization_service.viewer_may_self_approve(tenant, getattr(tenant, "subject", None)),
    }


@router.get("/api/author/reviews/context")
def review_context(change_set_id: UUID, tenant=Depends(deps.require_tenant)) -> Dict[str, Any]:
    denied = _review_gate(tenant)
    if denied is not None and denied.status_code != 404:
        return denied
    try:
        return CustomizationService.configured().review_context(
            tenant=tenant, change_set_id=str(change_set_id), gate_open=denied is None,
        )
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            return _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        return _customization_error(exc)
    except Exception as exc:
        return _customization_error(CustomizationServiceError("customization_review_failed", 503), cause=exc)


@router.post("/api/author/publication-requests")
def request_publication(
    req: PublicationRequest,
    tenant=Depends(deps.require_tenant),
) -> Dict[str, Any]:
    """Request continuation only. Independent approval stays off this route."""
    denied = _customization_gate(6, tenant)
    if denied is not None:
        return denied
    try:
        return CustomizationService.configured().request_publication(
            tenant=tenant, change_set_id=req.change_set_id
        )
    except (CustomizationServiceError, AuthorityError, ValueError) as exc:
        if isinstance(exc, CustomizationServiceError):
            return _customization_error(exc)
        if isinstance(exc, AuthorityError):
            return _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        return _customization_error(
            CustomizationServiceError("invalid_publication_request", 422)
        )
    except Exception as exc:
        return _customization_error(
            CustomizationServiceError("customization_publish_failed", 503), cause=exc
        )


@router.post("/api/author/confirmations")
def confirmation_lookup(
    req: ConfirmationLookupRequest,
    tenant=Depends(deps.require_tenant),
) -> Dict[str, Any]:
    """Return only an approval that an independent trusted actor already issued."""
    denied = _customization_gate(6, tenant)
    if denied is not None:
        return denied
    try:
        return CustomizationService.configured().pending_confirmation(
            tenant=tenant, receipt=req.dict()
        )
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            return _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        return _customization_error(exc)
    except Exception as exc:
        return _customization_error(
            CustomizationServiceError("customization_publish_failed", 503), cause=exc
        )


@router.post("/api/author/removals")
def remove_tool(
    req: RemovalRequest, tenant=Depends(deps.require_tenant)
) -> Dict[str, Any]:
    denied = _customization_gate(6, tenant)
    if denied is not None:
        return denied
    try:
        return CustomizationService.configured().stage_removal(
            tenant=tenant, tool_name=req.tool_name,
            expected_catalog_digest=req.expected_catalog_digest,
            idempotency_key=req.idempotency_key,
        )
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            return _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        return _customization_error(exc)
    except Exception as exc:
        return _customization_error(
            CustomizationServiceError("customization_stage_failed", 503), cause=exc
        )


@router.post("/api/author/removals/authority")
def removal_authority(
    req: RemovalAuthorityRequest, tenant=Depends(deps.require_tenant)
) -> Dict[str, Any]:
    """Return only the immutable tenant-row authority needed for removal CAS."""
    denied = _customization_gate(6, tenant)
    if denied is not None:
        return denied
    try:
        return CustomizationService.configured().removal_authority(
            tenant=tenant, tool_name=req.tool_name
        )
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            return _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        return _customization_error(exc)
    except Exception as exc:
        return _customization_error(
            CustomizationServiceError("customization_authority_read_failed", 503),
            cause=exc,
        )


@router.post("/api/author/rollback")
def rollback(req: RollbackRequest, tenant=Depends(deps.require_tenant)) -> Dict[str, Any]:
    denied = _customization_gate(6, tenant)
    if denied is not None:
        return denied
    try:
        result = CustomizationService.configured().rollback(
            tenant=tenant, change_set_id=req.change_set_id, idempotency_key=req.idempotency_key,
        )
        # P2: regret rate / generated-tool quality.
        _emit_author_event("author.rolled_back", tenant, {
            "change_set_id": req.change_set_id})
        return result
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            return _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        return _customization_error(exc)
    except Exception as exc:
        return _customization_error(
            CustomizationServiceError("customization_rollback_failed", 503), cause=exc
        )


@router.post("/internal/customization/confirm")
def confirm(req: InternalConfirmRequest, x_tenant_id: str | None = Header(default=None),
            x_approval_secret: str | None = Header(default=None)) -> Dict[str, Any]:
    """Independent approval endpoint. The authoring harness never gets this credential."""
    approval_secret = os.environ.get(
        "LEAF_CUSTOMIZATION_APPROVAL_SECRET", ""
    ).strip()
    try:
        secrets_match = hmac.compare_digest(
            (x_approval_secret or "").encode("ascii"),
            approval_secret.encode("ascii"),
        )
    except UnicodeEncodeError:
        secrets_match = False
    if (
        not x_tenant_id
        or not approval_secret
        or not x_approval_secret
        or not secrets_match
    ):
        return _customization_error(CustomizationServiceError("approval_authority_denied", 403))
    denied = _customization_gate(6, x_tenant_id)
    if denied is not None:
        return denied
    try:
        return CustomizationService.configured().confirm(tenant_id=x_tenant_id, change_set_id=req.change_set_id)
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            return _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        return _customization_error(exc)


@router.post("/internal/customization/deny")
def deny_publication(
    req: InternalConfirmRequest,
    x_tenant_id: str | None = Header(default=None),
    x_approval_secret: str | None = Header(default=None),
) -> Dict[str, Any]:
    """Independent denial endpoint. The harness cannot reach this route."""
    approval_secret = os.environ.get(
        "LEAF_CUSTOMIZATION_APPROVAL_SECRET", ""
    ).strip()
    try:
        secrets_match = hmac.compare_digest(
            (x_approval_secret or "").encode("ascii"),
            approval_secret.encode("ascii"),
        )
    except UnicodeEncodeError:
        secrets_match = False
    if not x_tenant_id or not approval_secret or not secrets_match:
        return _customization_error(
            CustomizationServiceError("approval_authority_denied", 403)
        )
    denied = _customization_gate(6, x_tenant_id)
    if denied is not None:
        return denied
    try:
        return CustomizationService.configured().deny_publication(
            tenant_id=x_tenant_id, change_set_id=req.change_set_id
        )
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            return _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        return _customization_error(exc)


def _require_dispatch(tenant_id: str | None, secret: str | None) -> str:
    if not tenant_id or not deps._dispatch_secret_ok(secret):
        raise CustomizationServiceError("dispatch_authority_denied", 403)
    return tenant_id


def _approved_definitions(tenant_id, change_id):
    import build_plan
    import integration_catalog_view as catalog

    change = CustomizationService.configured().store.get_change_set(
        tenant_id=tenant_id, change_set_id=change_id)
    if (change.tenant_id != tenant_id or change.change_set_id != change_id
            or not catalog.workspace(tenant_id, change.author_subject)
            or change.state is not customization_service.ChangeState.STAGING
            or not change.plan_confirmation_id or not change.plan_digest
            or not change.plan_json or len(change.plan_json) > build_plan.MAX_PLAN_BYTES):
        return []
    plan = build_plan.validate_plan(json.loads(change.plan_json))
    if (plan["target"] != (change.tool_target or "studio")
            or build_plan.canonical_bytes(plan).decode() != change.plan_json
            or build_plan.plan_digest(plan) != change.plan_digest):
        return []
    requested = set(build_plan.integration_slugs(plan))
    if not requested:
        return []
    result = []
    remaining = 65536 - 32
    for row in catalog.connected_integrations(tenant_id, definitions=True):
        if row["slug"] not in requested:
            continue
        item = {"slug": row["slug"], "tools": catalog.definition_tools(row)}
        if not item["tools"]:
            continue
        cost = len(json.dumps(item, separators=(",", ":"))) + 1
        if cost > remaining:
            return []
        remaining -= cost
        result.append(item)
    return result


@router.post("/internal/customization/integration-definitions")
async def integration_definitions(request: Request, x_tenant_id: str | None = Header(default=None),
                                  x_dispatch_secret: str | None = Header(default=None)):
    import integration_catalog_view as catalog

    headers = {"Cache-Control": "no-store"}

    async def read_body():
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 1024:
                return None
            raw.extend(chunk)
        # Accept only the single canonical UUID field, including for duplicate keys.
        match = re.fullmatch(rb'\s*\{\s*"change_set_id"\s*:\s*"([0-9a-f-]{36})"\s*\}\s*', raw)
        return match[1].decode("ascii") if match else None

    try:
        tenant = _require_dispatch(x_tenant_id, x_dispatch_secret)
        if not deps.auth_live() or not is_valid_tenant_id(tenant) or not catalog.workspace(tenant):
            return JSONResponse({"detail": "forbidden"}, 403, headers=headers)
    except Exception:
        return JSONResponse({"detail": "forbidden"}, 403, headers=headers)
    try:
        change_id = await asyncio.wait_for(read_body(), 0.5)
        if catalog.canonical_uuid(change_id):
            rows = await asyncio.wait_for(asyncio.to_thread(_approved_definitions, tenant, change_id), 1.5)
            return JSONResponse({"integrations": rows}, headers=headers)
    except Exception:
        pass
    return JSONResponse({"integrations": []}, headers=headers)


@router.get("/internal/customization/effective-catalog")
def customization_effective_catalog(
    x_tenant_id: str | None = Header(default=None),
    x_dispatch_secret: str | None = Header(default=None),
) -> Dict[str, Any]:
    """Resolve an already effective catalog, never activate Git main or a seed."""
    try:
        tenant_id = _require_dispatch(x_tenant_id, x_dispatch_secret)
        if not is_valid_tenant_id(tenant_id):
            raise CustomizationServiceError("tenant_identity_invalid", 403)
        if not deps.auth_live():
            raise CustomizationServiceError("customization_auth_required", 503)
        # Mutation rollout flags do not revoke an already published catalog.
        # The authority and materializer each read the pointer. Check the actual
        # materialized generation and re-read authority to bound a publish race.
        for _ in range(2):
            pin = customization_service.effective_catalog_pin(tenant_id)
            if pin is None:
                raise CustomizationServiceError("effective_catalog_authority_unavailable", 503)
            commit, digest = pin.get("catalog_commit"), pin.get("effective_catalog_digest")
            if (not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}", commit)
                    or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
                raise CustomizationServiceError("effective_catalog_unavailable", 503)
            directory = customization_service.effective_catalog_dir(tenant_id)
            if directory is None:
                raise CustomizationServiceError("effective_catalog_unavailable", 503)
            if directory.parent.name != tenant_id or directory.name != commit:
                continue
            observed = subprocess.run(
                ["git", *customization_service._git_trust(directory), "-C", str(directory),
                 "rev-parse", "HEAD"],
                check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10,
            ).stdout.strip()
            with (directory / "registry.json").open("rb") as stream:
                actual_digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if (observed == commit and actual_digest == digest
                    and customization_service.effective_catalog_pin(tenant_id) == pin):
                return JSONResponse(
                    content={"tenant_id": tenant_id, "catalog_commit": commit, "catalog_digest": digest},
                    headers={"Cache-Control": "no-store"},
                )
        raise CustomizationServiceError("effective_catalog_unavailable", 503)
    except CustomizationServiceError as exc:
        return _customization_error(exc)
    except Exception as exc:
        return _customization_error(
            CustomizationServiceError("effective_catalog_unavailable", 503), cause=exc
        )


@router.post("/internal/customization/staged")
def customization_staged(
    req: InternalStagedRequest,
    x_tenant_id: str | None = Header(default=None),
    x_dispatch_secret: str | None = Header(default=None),
) -> Dict[str, Any]:
    try:
        tenant_id = _require_dispatch(x_tenant_id, x_dispatch_secret)
        denied = _customization_gate(5, tenant_id)
        if denied is not None:
            return denied
        result = CustomizationService.configured().record_staged_callback(
            tenant_id=tenant_id,
            receipt=req.receipt,
        )
        # P2: requested -> STAGED -> published funnel middle. The harness's
        # staged callback is the one place a successful stage lands.
        _emit_author_event("author.staged", tenant_id, {"source": "harness"})
        return result
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            return _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        return _customization_error(exc)


@router.post("/internal/customization/authorize-publish")
def customization_authorize_publish(
    req: InternalAuthorizePublishRequest,
    x_tenant_id: str | None = Header(default=None),
    x_dispatch_secret: str | None = Header(default=None),
) -> Dict[str, Any]:
    try:
        tenant_id = _require_dispatch(x_tenant_id, x_dispatch_secret)
        denied = _customization_gate(6, tenant_id)
        if denied is not None:
            return denied
        return CustomizationService.configured().authorize_publish_callback(
            tenant_id=tenant_id,
            receipt=req.receipt,
            expected_main_sha=req.expected_main_sha,
        )
    except (CustomizationServiceError, AuthorityError) as exc:
        if isinstance(exc, AuthorityError):
            return _customization_error(
                CustomizationServiceError(exc.reason_code, 403), from_authority=True
            )
        return _customization_error(exc)
    except Exception as exc:
        return _customization_error(
            CustomizationServiceError("customization_confirmation_failed", 503), cause=exc
        )
