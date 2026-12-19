"""Trusted orchestration for the frozen customization HTTP contract.

Only this module bridges HTTP-facing data to the durable coordination store and
the isolated tenant Git repository. It never treats a mutable checkout or a
request-supplied tenant, role, release, or digest as authority.
"""
from __future__ import annotations

import errno
import hashlib
import hmac
import io
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import zipfile
from contextlib import contextmanager
try:  # POSIX advisory locking; the deployed runtime is Linux
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit
from uuid import uuid4

from psycopg import Error as PostgresError

import author_quota
import agent_gate
import agent_policy
import build_plan
import change_classifier
import customization_flags
import deps
import entitlements
import platform_link
from branch_tools.package_check import MAX_PACKAGE_BYTES, check_branch_package
from branch_tools import online_signer, tenant_catalog, tenant_publish, ui_save_validate
from branch_tools.dev_publish import (
    DevPublishError, DevPublishResult, publish_branch_package, read_branch_publication,
)
from customization_authority import (
    AuthorityError, BuilderEntitlement, CustomizationAuthority,
    HmacConfirmationSigner, PublishRequest, StaffAuthority, StagedChange,
    TenantBinding,
)
from customization_flags import RolloutMode, enabled, mode
from customization_models import (
    ChangeSet, ChangeSetNotFoundError, ChangeState, ChangeSetConflictError,
    IdempotencyReplayError, InvalidTransitionError, RetryTargetInvalidError, require_uuid,
)
from customization_postgres_store import PostgresCustomizationStore
from customization_store import (
    NAMED_CREATE_PREFIX, SYNC_STAGE_OWNER_PREFIX, CustomizationRepository, SQLiteCustomizationStore,
    clean_model_id,
)
from platform_release_policy import PlatformReleasePolicyError, classify_path, load_policy
from tool_record_fields import (
    ToolRecordFieldError, validate_graph_input,
    parse_catalog_record_fields_json, canonicalize_catalog_record_fields,
)
from solar_authored_graph import reads_graph


CONTRACT = "leaf.customization.v1"
CUSTOMIZATION_ERROR_MESSAGES = {
    "tool_published": "This tool is published, so it cannot be deleted here. Remove it from your tools instead.",
    "tool_publication_pending": "This tool is being published, so it cannot be deleted.",
    "tool_build_in_progress": "This build has not finished. Withdraw it instead.",
    "tool_not_deletable": "This build cannot be deleted.",
    "tool_in_use": "A project still uses this tool version. Switch the project to another version first.",
    "author_budget_exhausted": "This build reached the turn's spending limit before it finished.",
    "customization_tenant_repo_busy": "Build failed: the tool repository is busy with another build. Try again in a minute.",
    "customization_author_job_failed": "Build failed: the tool could not be built. Try again, or describe the tool differently.",
    "stage_sync_abandoned": "Build failed: the build stopped before it finished. Ask for it again.",
    "customization_stage_in_progress": "Build not started: this build is already running. Wait for it to finish.",
    "customization_stage_previous_attempt": "Build not started: the previous attempt is still finishing or was abandoned. Try again shortly.",
    "budget_target_unsupported": "A spending limit is only supported for Studio tool builds.",
    "customization_stage_queue_full": "Tool builds are busy right now. This request was not queued and was not counted against your daily builds. Try again in a few minutes.",
    "customization_stage_queue_unavailable": "Tool builds are temporarily unavailable. This request was not queued and was not counted against your daily builds.",
    "revision_target_missing": "This Branch tool has no published version to revise. Publish a version first, or create a new tool.",
    "invalid_stage_source_request": "Invalid staged source request.",
    "stage_source_not_available": "Staged source is not available.",
    "stage_source_failed": "Staged source could not be read.",
    "stale_base": (
        "Another tool with the same name or files was published since this one was built. "
        "Rebuild it on the latest catalog."
    ),
    "archicad_target_unavailable": "Archicad builds require staged authoring in build mode.",
    "archicad_create_only": "Archicad authoring only supports creating a new tool.",
    "invalid_tool_identity": "Invalid tool name or version.",
    "branch_version_revoked": "That tool version has been revoked and cannot be pinned.",
    "revit_target_unavailable": "Revit builds require staged authoring in build mode.",
    "revit_create_only": "Revit authoring only supports creating a new tool.",
    "customization_stage_disabled": (
        "Tool authoring is not enabled for this workspace in this environment. "
        "The approved request was not executed."
    ),
    "customization_publish_disabled": (
        "Tool publication is not enabled for this workspace in this environment. "
        "The approved request was not executed."
    ),
    "invalid_stage_request": (
        "The requested authoring mode is not supported by the protected authoring path. "
        "Use build mode."
    ),
    "builder_entitlement_missing": (
        "This workspace does not have the builder entitlement required for tool authoring."
    ),
    "customization_harness_unavailable": (
        "Protected tool authoring is temporarily unavailable. "
        "The approved request was not executed."
    ),
    "idempotency_key_required": (
        "Tool authoring requires a request identity. The approved request was not executed."
    ),
    "idempotency_replay": (
        "This build request matches an earlier one that is still running or used different details. "
        "Open the existing build, or ask for the build again in different words."
    ),
    "tenant_identity_binding_unavailable": (
        "Tool authoring requires a verified workspace identity for the requester. "
        "The approved request was not executed."
    ),
    "stage_authority_invalid": (
        "Studio could not confirm this build came from your current conversation, so it was not started. Ask for it again."
    ),
    "stage_grant_expired": "This build waited too long and was not started. Ask for it again.",
    "stage_grant_exhausted": (
        "This build was tried twice and could not be finished. Ask for it again. "
        "This build waited in line, so it ran without connected services. "
        "If it needs one, ask again when the line is short."
    ),
    "stage_grant_turn_open": "The conversation that asked for this build was stopped, so it was not started. Ask for it again.",
    "stage_grant_refused": "Your access changed while this request waited. It was not started.",
    "stage_grant_unavailable": "This build could not be checked and was not started. Ask for it again.",
    "stage_grant_withdrawn": "This build was withdrawn before it started.",
    "stage_grant_cancelled": "This build was stopped from the conversation before it started.",
    "invalid_host_run_request": "Invalid test run request. Send an args object and an optional positive units_per_m.",
    "host_run_request_too_large": "The test run arguments are too large.",
    "host_run_package_unsupported": "This package is too large or not plain text, so it cannot run in Studio.",
    "host_emulator_unavailable": "The Studio host emulator is temporarily unavailable. Try again shortly.",
    "host_run_timeout": "The test run took too long and was stopped.",
    "host_run_failed": "The test run could not be completed.",
    "stale_parent": "This tool has a newer version. Reload the latest version before saving UI edits.",
    "invalid_ui_save_request": "Invalid UI save request.",
    "ui_save_request_too_large": "The UI save request is too large.",
    "ui_save_invalid": "UI-only save only allows presentation changes inside tool.json.",
    "ui_save_target_unsupported": "UI-only save is only supported for CAD tool packages.",
}

MAX_STAGED_SOURCE_BYTES = 256 * 1024
_FAILED_RETRY_MAX_HOPS = 32
DEFAULT_DB = Path(__file__).resolve().parent / "customization.db"
_configured_lock = threading.Lock()
_configured_services: dict[str, "CustomizationService"] = {}
_LOG = logging.getLogger(__name__)


def finish_stage_authority_for_change(change: ChangeSet) -> None:
    """Terminal stage cleanup cannot undo a validated durable stage result."""
    if change.state not in {ChangeState.STAGED, ChangeState.FAILED}:
        return
    try:
        import turn_runner
        turn_runner.finish_stage_authority(
            change.tenant_id, change.authority_session_id,
            change.authority_turn_id, change.author_subject,
            stop_reason="stage_complete" if change.state is ChangeState.STAGED else "stage_failed",
        )
    except Exception as exc:
        _LOG.warning("stage_authority_cleanup_failed: exception=%s", type(exc).__name__)


class _LiveTurnStages:
    """In-process outcomes of live-turn author jobs run off the request thread.

    2026-12-16 staging: the harness back-edge held POST /api/author open for the
    whole ~140 s author job, the edge proxy cut it at ~125 s (524), and the
    model's retries were refused while the job still ran. The live-turn path now
    answers 202 at once and runs the job here; the harness re-POSTs the same
    request to collect the exact receipt and spend. Bounded (entries and age),
    keyed by the exact request, and an outcome is handed out once.
    """

    MAX_ENTRIES = 256
    TTL_S = 1800.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, ...], dict[str, Any]] = {}

    def _prune(self, now: float) -> None:
        stale = [key for key, entry in self._entries.items()
                 if entry["done"] and now - entry["at"] > self.TTL_S]
        for key in stale:
            del self._entries[key]

    def start(self, key: tuple[str, ...], change_set_id: str) -> bool:
        """Register a running job; False when the bound is full of live jobs."""
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            if len(self._entries) >= self.MAX_ENTRIES:
                done = [k for k, e in self._entries.items() if e["done"]]
                if not done:
                    return False
                del self._entries[min(done, key=lambda k: self._entries[k]["at"])]
            self._entries[key] = {"change_set_id": change_set_id, "done": False,
                                  "result": None, "error": None, "at": now}
            return True

    def finish(self, key: tuple[str, ...], *, result: dict[str, Any] | None = None,
               error: BaseException | None = None) -> None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                entry.update(done=True, result=result, error=error, at=time.monotonic())

    def take(self, key: tuple[str, ...]) -> dict[str, Any] | None:
        """The entry; a finished one is removed so its spend is reported once."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry["done"]:
                del self._entries[key]
            return dict(entry) if entry is not None else None

    def forget(self, key: tuple[str, ...]) -> None:
        with self._lock:
            self._entries.pop(key, None)


_LIVE_TURN_STAGES = _LiveTurnStages()


_REPOSITORY_VISIBILITY_DELAYS = (0.0, 1.0, 2.0, 4.0, 8.0, 15.0, 30.0)
# Bound the extra wait to the rare dangling-worktree recovery path.
_DANGLING_RECHECK_S = 0.25
# The harness's closed 409 codes for a publish that lost for good (a lost
# expected-head CAS, a remote that did not accept). Only these end a change
# SUPERSEDED; anything else, including an unreadable 409, stays recoverable.
_HARNESS_PUBLISH_LOST = frozenset({"publish_conflict", "publish_not_accepted"})
_BRANCH_VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


_DIAGNOSTIC_CODES = frozenset({
    "customization_refused",
    "git_failed",
    "git_show_failed",
    "git_dir_unset",
    "path_unresolvable",
    "head_missing",
    "harness_unconfigured",
    "harness_provision_failed",
    "provision_response_malformed",
    "provision_response_tenant_mismatch",
    "provision_response_commit_malformed",
    "provision_ref_not_visible",
    "platform_store_unavailable",
    "binding_resolution_failed",
    "harness_remove_failed",
    "harness_stage_job_failed",
    "harness_stage_failed",
    "staged_receipt_not_a_mapping",
    "stale_base",
    "harness_publish_lost",
    "harness_publish_failed",
    "publish_commit_not_a_string",
    "catalog_process_lock_timeout",
    "catalog_worker_lock_timeout",
    "catalog_worktree_add_failed",
    "catalog_dangling_move_failed",
    "catalog_head_probe_failed",
    "catalog_head_pending",
    "catalog_commit_mismatch",
    "catalog_digest_mismatch",
    "catalog_worktree_verification_failed",
    "catalog_symlink_rejected",
    "catalog_containment_rejected",
    "catalog_pin_missing",
    "catalog_authority_disappeared",
    "catalog_authority_changed",
    "catalog_authority_unavailable",
    "catalog_directory_failed",
    "catalog_pin_lookup_failed",
    "catalog_authority_appeared",
    "author_quota_store_failed",
    "missing_authority_tuple",
    "authority_tuple_rejected",
    "customization_unexpected_failure",
    "change_set_not_found",
    "idempotency_subject_mismatch",
    "idempotency_graph_input_mismatch",
    "idempotency_request_mismatch",
    "idempotency_plan_spent",
    "idempotency_retry_chain_exhausted",
})


def refund_unstarted_build(
    tenant_id: str, change_set_id: str, *, log: logging.Logger | None = None,
) -> None:
    log = _LOG if log is None else log
    try:
        refunded = author_quota.refund_unstarted(tenant_id, change_set_id)
        log.info(
            "author_quota_refund_unstarted: change_set=%s refunded=%s",
            change_set_id, refunded,
        )
    except Exception as exc:  # noqa: BLE001 - terminal state wins
        log.warning(
            "author_quota_refund_unstarted_failed: exception=%s",
            type(exc).__name__,
        )


class CustomizationServiceError(RuntimeError):
    harness_not_called = False

    def __init__(
        self, code: str, status_code: int = 409, detail: str = "", *,
        diagnostic_code: str | None = None, cause: BaseException | None = None,
        failures: list[dict[str, str]] | None = None,
    ) -> None:
        super().__init__(code)
        self.code, self.status_code = code, status_code
        self.harness_not_called = code == "stage_grant_cancelled"
        selected = detail if diagnostic_code is None else diagnostic_code
        self.diagnostic_code = (
            selected if type(selected) is str and selected in _DIAGNOSTIC_CODES
            else "customization_refused"
        )
        self.exception_type = type(cause).__name__ if isinstance(cause, BaseException) else None
        # Legacy readers receive the validated branch code only.
        self.detail = self.diagnostic_code
        self.failures = [
            {"rule": str(item.get("rule", ""))[:100],
             "path": str(item.get("path", ""))[:300],
             "message": str(item.get("message", ""))[:300]}
            for item in (failures or [])[:50]
        ]


def _finite_cost(value: Any) -> float | None:
    """A reported USD spend: a finite JSON number >= 0 (never bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    cost = float(value)
    return cost if math.isfinite(cost) and cost >= 0 else None


# Harness /author/stage refusals that come before any model step (validation, grant,
# disabled, authority, pool cooldown): a budgeted call spent nothing on them. 422 is
# deliberately absent: post-model tool-name and contract validation answer 422 too.
# A body carrying author_spend_unknown (the harness ran the model but could not
# meter it) is never zeroed, whatever its status.
_HARNESS_PRE_MODEL_REFUSAL_STATUSES = frozenset({400, 401, 403, 404, 409, 429})


def _record_provider_author_turns(tenant_id: str, change: ChangeSet, body: Any, *, failed: bool) -> None:
    """Meter the paid model steps of this stage invocation, including refused proposals."""
    if not isinstance(body, dict):
        return
    # Older harnesses emitted token counts only for native GPT-5.
    legacy = "provider_author_turns" not in body
    key = "openai_author_turns" if legacy else "provider_author_turns"
    if key not in body:
        return
    turns = body[key]
    try:
        if not isinstance(turns, list) or not turns or len(turns) > 24:
            raise ValueError("invalid author turns")
        import agent_ledger
        import api_cost_meter
        for step in turns:
            if not isinstance(step, dict):
                raise ValueError("invalid author step")
            incoming, outgoing = step.get("input_tokens"), step.get("output_tokens")
            if not all(type(n) is int and 0 <= n < 10**15 for n in (incoming, outgoing)):
                raise ValueError("invalid token counts")
            provider = step.get("provider", "openai" if legacy else None)
            model = step.get("model", "gpt-5" if legacy else None)
            if provider not in ("openai", "gateway") or not isinstance(model, str) or not model:
                raise ValueError("invalid author identity")
            if provider == "gateway" and step.get("gateway_preset") != "openrouter":
                raise ValueError("invalid gateway preset")
            usage = {k: step[k] for k in ("gateway_preset", "provider_request_id", "cost_source",
                                          "usage_incomplete", "total_cost_usd", "cache_read_input_tokens")
                     if k in step}
            usage.update(provider=provider, model=model, input_tokens=incoming,
                         output_tokens=outgoing, cost_tokens=incoming + outgoing)
            if "cache_read_input_tokens" not in usage and legacy:
                usage["cache_read_input_tokens"] = 0
            fields = api_cost_meter.usage_record_fields(usage, dispatch_source=None)
            if api_cost_meter.estimate_turn_cost(fields)["unmetered"]:
                fields["cost_source"] = "unknown"
                body["author_spend_unknown"] = True
            if not agent_ledger.append({
                "tenant_id": tenant_id, "session_id": change.change_set_id,
                "turn_id": str(uuid4()), "tools_called": ["branch_author"],
                "stop_reason": "error" if failed else "end_turn", **fields,
            }):
                raise RuntimeError("ledger write failed")
    except Exception:
        # Never retry a staged mutation over a ledger failure.
        body["author_spend_unknown"] = True
        logging.getLogger(__name__).warning("Branch author usage unavailable")


def _author_cost_usd(body: Any) -> float | None:
    """The harness author spend: top-level author_cost_usd, else telemetry.total_cost_usd."""
    if not isinstance(body, Mapping) or body.get("author_spend_unknown") is True:
        return None
    cost = _finite_cost(body.get("author_cost_usd"))
    if cost is None and isinstance(body.get("telemetry"), Mapping):
        cost = _finite_cost(body["telemetry"].get("total_cost_usd"))
    return cost


class StageBaseMismatchError(CustomizationServiceError):
    """The harness refused before creating a private change ref."""

    def __init__(self) -> None:
        super().__init__("customization_stage_base_mismatch", 409)


_CAD_PACKAGE_ROOTS = {"branch": "branch-tools", "archicad": "archicad-tools", "revit": "revit-tools"}
_ARCHICAD_DIAGNOSTIC_CODE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_DIAGNOSTIC_FILE = re.compile(r"[A-Za-z0-9_./-]{1,120}")


def _valid_cad_package_path(path: str, target: str | None) -> bool:
    root, _, name = path.partition("/")
    return (root == _CAD_PACKAGE_ROOTS.get(target)
            and bool(re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", name)))


def _require_publishable_target(change: ChangeSet) -> None:
    # F3: every CAD target (Branch, Archicad, Revit) publishes through the tenant catalog.
    return None


def _stage_request_fingerprint(
    description: str, target: str | None = None, *, create_name: str | None = None,
) -> str:
    if create_name is not None:
        target = target if target in _CAD_PACKAGE_ROOTS else None
        payload = json.dumps({"create_name": create_name, "description": description, "target": target},
                             sort_keys=True, separators=(",", ":"))
        # Separate the named request from the hash domain for a plain prompt.
        return hashlib.sha256(b"\x00" + payload.encode("utf-8")).hexdigest()
    payload = description if target not in _CAD_PACKAGE_ROOTS else json.dumps(
        {"description": description, "target": target}, sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _stage_request_details(change: ChangeSet) -> tuple[str | None, str | None]:
    """Decode the name bound to a queued create, or read a legacy plain prompt."""
    prompt = getattr(change, "request_description", None)
    if (getattr(change, "change_kind", None) == "create" and isinstance(prompt, str)
            and prompt.startswith(NAMED_CREATE_PREFIX)):
        name, separator, description = prompt[len(NAMED_CREATE_PREFIX):].partition("\n")
        if (separator and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) and len(name) <= 64
                and _stage_request_fingerprint(description, change.tool_target, create_name=name)
                == change.request_fingerprint):
            return description, name
        if _stage_request_fingerprint(prompt, change.tool_target) != change.request_fingerprint:
            raise CustomizationServiceError("customization_stage_failed", 503)
    return prompt, None


def _stage_tool_name(change: ChangeSet, create_name: str | None) -> str | None:
    plan_json = getattr(change, "plan_json", None)
    return json.loads(plan_json)["tool_name"] if plan_json else create_name


def _stage_request_matches(change: ChangeSet) -> bool:
    description, name = _stage_request_details(change)
    return (isinstance(description, str)
            and _stage_request_fingerprint(description, change.tool_target, create_name=name)
            == change.request_fingerprint)


def _after_failed_key(key: str, change_set_id: str) -> str:
    payload = json.dumps([key, change_set_id], separators=(",", ":"))
    return "after-failed:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _valid_compile_attempts(attempts: Any, target: str | None = None) -> bool:
    def integer(value: Any, low: int, high: int) -> bool:
        return type(value) is int and low <= value <= high

    if not isinstance(attempts, list) or len(attempts) > 8:
        return False
    previous = 0
    for attempt in attempts:
        if not isinstance(attempt, dict) or attempt.keys() not in (
                {"n", "decision", "errors", "diagnostics"},
                {"n", "decision", "errors", "diagnostics", "source_decoded"}):
            return False
        if (not integer(attempt["n"], previous + 1, 8)
                or attempt["decision"] not in ("accept", "compile_failed", "malformed", "unavailable")
                or not integer(attempt["errors"], 0, 10000)):
            return False
        previous = attempt["n"]
        if "source_decoded" in attempt:
            decoded = attempt["source_decoded"]
            if (attempt["decision"] != "accept" or not isinstance(decoded, dict)
                    or decoded.keys() != {"entities", "original_sha256", "compiled_sha256"}
                    or not integer(decoded["entities"], 1, 10000)
                    or any(not isinstance(decoded[key], str) or not re.fullmatch(r"[0-9a-f]{64}", decoded[key])
                           for key in ("original_sha256", "compiled_sha256"))
                    or decoded["original_sha256"] == decoded["compiled_sha256"]):
                return False
        diagnostics = attempt["diagnostics"]
        if not isinstance(diagnostics, list) or len(diagnostics) > 10:
            return False
        for diagnostic in diagnostics:
            if not isinstance(diagnostic, dict) or diagnostic.keys() != {"code", "file", "line"}:
                return False
            if (not isinstance(diagnostic["code"], str) or not diagnostic["code"]
                    or not isinstance(diagnostic["file"], str)
                    or not integer(diagnostic["line"], 0, 1000000)):
                return False
            if target not in ("archicad", "revit") and (
                not re.fullmatch(r"CS[0-9]{4}|scan|unparsed", diagnostic["code"])
                or not _DIAGNOSTIC_FILE.fullmatch(diagnostic["file"])
            ):
                return False
    return True


_SCHEMA_IDENTITY_MAX_DEPTH = 128
_UNCLASSIFIABLE = object()


def _schema_identity(value: Any, depth: int = 0) -> Any:
    """A comparison form in which every scalar keeps its exact JSON type.

    Python equality says True == 1 == 1.0, so it cannot tell a schema change
    from no change. Fails closed: a non-string key, a non-JSON value or a
    value nested deeper than the bound is unclassifiable and equals nothing.
    """
    if depth > _SCHEMA_IDENTITY_MAX_DEPTH:
        return _UNCLASSIFIABLE
    kind = type(value)
    if value is None or kind is bool or kind is int or kind is str:
        return (kind.__name__, value)
    if kind is float:
        return ("float", repr(value))
    if kind is list:
        items = [_schema_identity(item, depth + 1) for item in value]
        if any(item is _UNCLASSIFIABLE for item in items):
            return _UNCLASSIFIABLE
        return ("list", tuple(items))
    if kind is dict:
        if any(type(key) is not str for key in value):
            return _UNCLASSIFIABLE
        items = [(key, _schema_identity(item, depth + 1)) for key, item in value.items()]
        if any(item is _UNCLASSIFIABLE for _, item in items):
            return _UNCLASSIFIABLE
        return ("dict", tuple(sorted(items, key=lambda pair: pair[0])))
    return _UNCLASSIFIABLE


def _schema_equal(left: Any, right: Any) -> bool:
    left_form = _schema_identity(left)
    right_form = _schema_identity(right)
    if left_form is _UNCLASSIFIABLE or right_form is _UNCLASSIFIABLE:
        return False
    return left_form == right_form


def _revision_schema_change(base: Any, staged: Any) -> str:
    """Classify only unchanged schemas and top-level property additions.

    Every comparison is by exact JSON type (_schema_equal), never Python
    equality, so a true in a schema never matches a 1.
    """
    if _schema_equal(base, staged):
        return "same"
    if (not isinstance(base, dict) or not isinstance(staged, dict)
            or base.get("type") != "object" or staged.get("type") != "object"):
        return "breaking"
    if not _schema_equal({key: value for key, value in base.items() if key != "properties"},
                         {key: value for key, value in staged.items() if key != "properties"}):
        return "breaking"
    base_properties = base.get("properties", {})
    staged_properties = staged.get("properties", {})
    if (not isinstance(base_properties, dict) or not isinstance(staged_properties, dict)
            or any(not isinstance(key, str) for key in base_properties)
            or any(not isinstance(key, str) for key in staged_properties)):
        return "breaking"
    if "required" in base:
        required = base["required"]
        if (not isinstance(required, list)
                or any(not isinstance(key, str) for key in required)
                or len(set(required)) != len(required)
                or any(key not in base_properties for key in required)):
            return "breaking"
    if any(key not in staged_properties or not _schema_equal(value, staged_properties[key])
           for key, value in base_properties.items()):
        return "breaking"
    added = set(staged_properties) - set(base_properties)
    if not added or any(not isinstance(staged_properties[key], (dict, bool)) for key in added):
        return "breaking"
    return "additive"


def database_path() -> Path:
    raw = os.environ.get("LEAF_CUSTOMIZATION_DB", "").strip()
    return Path(raw) if raw else DEFAULT_DB


def customization_store_mode() -> str:
    selected = os.environ.get("LEAF_CUSTOMIZATION_STORE", "sqlite").strip().lower()
    if selected not in {"sqlite", "postgres"}:
        raise CustomizationServiceError("customization_store_unsupported", 503)
    return selected


def _path_key(path: Path, *, resolve: bool) -> str:
    candidate = path.expanduser()
    if resolve:
        candidate = candidate.resolve(strict=False)
    normalized = os.path.normcase(os.path.abspath(os.path.normpath(str(candidate))))
    if normalized.startswith("\\\\?\\UNC\\"):
        return "\\\\" + normalized[8:]
    if normalized.startswith("\\\\?\\"):
        return normalized[4:]
    return normalized


def _path_within(path: Path, root: Path, *, resolve: bool = True) -> bool:
    candidate_key = _path_key(path, resolve=resolve)
    root_key = _path_key(root, resolve=resolve)
    try:
        return os.path.commonpath((candidate_key, root_key)) == root_key
    except ValueError:
        return False


def _shared_sqlite_path(path: Path) -> bool:
    """Identify the deployed shared EFS authority path.

    SQLite cannot coordinate overlapping ECS tasks on EFS. Customization stays
    unavailable there until the authority moves to PostgreSQL.
    """
    shared_root = Path("/data/state")
    return _path_within(path, shared_root, resolve=False) or _path_within(
        path, shared_root, resolve=True
    )


def _canonical_database_key(path: Path) -> str:
    return os.path.normcase(str(path.expanduser().resolve(strict=False)))


def reset_configured_services() -> None:
    """Clear the process cache. Intended for tests that replace a DB in place."""
    with _configured_lock:
        _configured_services.clear()


def _secret(name: str) -> bytes:
    value = os.environ.get(name, "").strip()
    if not value:
        raise CustomizationServiceError("customization_not_configured", 503)
    return value.encode("utf-8")


def _tenant_id(value: Any) -> str:
    """Return the one canonical tenant identity used by flags, stores and paths.

    Inline LITERAL restatement of tenant_id_validator.TENANT_ID_PATTERN — a
    literal fullmatch is a taint barrier static analysis proves, and every
    tenant-derived path in this module flows through here. Pinned equal to the
    canonical rule by server/tests/test_codeql_barrier_literals.py.
    """
    m = re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", str(value).strip())
    if m is None:
        raise CustomizationServiceError("tenant_identity_invalid", 403)
    return str(m.group(0))


def _harness_config() -> tuple[str, str]:
    """The (url, secret) pair exactly as the stage dispatch will use them —
    one normalization, shared by the pre-charge guard and ``_harness_stage``,
    so the two can never diverge on what "configured" means."""
    return (os.environ.get("LEAF_AUTHOR_HARNESS_URL", "").strip().rstrip("/"),
            os.environ.get("LEAF_HARNESS_SECRET", "").strip())


def _stage_queue_limit() -> int:
    value = os.environ.get("LEAF_CUSTOMIZATION_STAGE_MAX_QUEUED", "").strip()
    try:
        limit = int(value) if value.isascii() and value.isdecimal() else 0
    except ValueError:
        return 0
    return limit if 1 <= limit <= 10000 else 0


def _stage_queue_status_enabled() -> bool:
    return os.environ.get("LEAF_CUSTOMIZATION_STAGE_QUEUE_STATUS", "").strip() == "1"


def _stage_estimate_s() -> int:
    value = os.environ.get("LEAF_CUSTOMIZATION_STAGE_ESTIMATE_S", "").strip()
    try:
        estimate = int(value) if value.isascii() and value.isdecimal() else 0
    except ValueError:
        return 0
    return estimate if 1 <= estimate <= 3600 else 0


def _stage_worker_count() -> int:
    value = os.environ.get("LEAF_CUSTOMIZATION_STAGE_WORKERS", "").strip()
    try:
        workers = int(value) if value.isascii() and value.isdecimal() else 1
    except ValueError:
        return 1
    return workers if 1 <= workers <= 4 else 1


def author_model_from_grant(credential_grant: Any) -> str | None:
    """The author model a server-resolved per-turn grant pins (the guest trial
    pins its trial model there), or None. Only an allowlisted id is returned,
    so a malformed value never reaches the harness and the env default stands."""
    if not isinstance(credential_grant, Mapping):
        return None
    model = credential_grant.get("model")
    import turn_runner
    return model if turn_runner.is_allowed_model(model) else None


def _harness_stage_timeout_s() -> float:
    """Wait beyond the harness budget so a client retry cannot race its lease."""
    try:
        author_budget = float(os.environ.get("LEAF_AUTHOR_TIMEOUT_S", "300"))
    except ValueError:
        author_budget = 300.0
    if not 5 <= author_budget <= 900:
        author_budget = 300.0
    fallback = author_budget + 15.0
    try:
        configured = float(os.environ.get(
            "LEAF_CUSTOMIZATION_HARNESS_STAGE_TIMEOUT_S", str(fallback)
        ))
    except ValueError:
        return fallback
    if configured <= author_budget or configured > author_budget + 300:
        return fallback
    return configured


def _harness_misconfigured() -> bool:
    """True when no usable authoring harness is configured here.

    Deterministic, so ``stage()`` refuses BEFORE charging the daily authoring
    quota. Total by construction rather than shape-by-shape: it PREPARES the
    same request ``_harness_stage`` will send, so everything the HTTP client
    refuses without any network I/O — a URL that is not an http(s) origin, an
    invalid port, a malformed IPv6 literal, a secret that is not a valid
    header value — refuses here first, as does a blank secret (the harness's
    caller gate 401s every dispatch; same definition of "configured" as the
    repo-preparation fallback). The boundary: this guard owns the app's own
    harness configuration as validated client-side at prepare time. Anything
    past prepare (proxy/DNS/TLS/connect, a secret the harness REJECTS) is
    transport or harness state whose outcome is ambiguous or external, and
    such an attempt is charged like any other refused-in-flight attempt — a
    timed-out dispatch may well have reached the harness and spent.
    """
    url, secret = _harness_config()
    if not secret:
        return True
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return True
        # http.client's own pre-I/O gate: header values are sent Latin-1, so a
        # secret outside that repertoire can never be dispatched by this client
        # and is configuration error, not harness state.
        secret.encode("latin-1")
        import requests
        requests.models.PreparedRequest().prepare(
            method="POST", url=f"{url}/author/stage",
            headers={"X-Harness-Secret": secret},
        )
    except Exception:  # noqa: BLE001 - anything the client refuses locally
        return True
    return False


def _git_trust(*paths: Path) -> list[str]:
    """Return command-scope `safe.directory` flags for exactly these paths.

    Tenant repos live on EFS and can be owned by the access-point UID rather than
    the container UID, so git refuses them with "detected dubious ownership".
    Running as root does not bypass that check. The harness already handles this
    (harness/src/ports/impl/tenantRepoProvider.ts trustSharedRepo); this is the
    Python side of the same problem.

    Command scope is protected configuration, which is what git requires for
    safe.directory, and unlike the harness's `git config --global` it needs no
    writable HOME. The app runs as root and the broker as UID 10001, so a
    HOME-dependent approach would work in one and not the other.

    Exact resolved paths only. A wildcard would trust every repository on the
    volume, which is not the same statement at all.
    """
    flags: list[str] = []
    for path in paths:
        try:
            resolved = str(path.resolve(strict=False))
        except OSError:
            resolved = str(path)
        flags.extend(("-c", f"safe.directory={resolved}"))
    return flags


def _git(bare: Path, *args: str, strip: bool = True) -> str:
    try:
        result = subprocess.run(
            ["git", *_git_trust(bare), "--git-dir", str(bare), *args],
            check=True, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CustomizationServiceError(
            "tenant_repository_unavailable", 503,
            diagnostic_code="git_failed", cause=exc,
        ) from exc
    return result.stdout.strip() if strip else result.stdout


def _git_object_types(bare: Path, object_names: list[str]) -> list[str | None]:
    """One ``git cat-file --batch-check`` for many objects; the type per name, None if missing.

    Bounded: callers pass at most a few hundred validated ``<sha>:<path>`` names, so a
    lookup over many published rows is one subprocess, never one per row. Fails closed:
    a git failure or a reply that does not line up with the request raises.
    """
    if not object_names:
        return []
    if any(not name or "\n" in name or " " in name for name in object_names):
        raise CustomizationServiceError("tenant_repository_unavailable", 503, diagnostic_code="git_failed")
    try:
        result = subprocess.run(
            ["git", *_git_trust(bare), "--git-dir", str(bare), "cat-file", "--batch-check=%(objecttype)"],
            check=True, text=True, input="\n".join(object_names) + "\n",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CustomizationServiceError(
            "tenant_repository_unavailable", 503,
            diagnostic_code="git_failed", cause=exc,
        ) from exc
    lines = result.stdout.splitlines()
    if len(lines) != len(object_names):
        raise CustomizationServiceError("tenant_repository_unavailable", 503, diagnostic_code="git_failed")
    return [None if line.endswith(" missing") else line.strip() for line in lines]


def _git_blob(bare: Path, object_name: str) -> bytes:
    try:
        result = subprocess.run(
            ["git", *_git_trust(bare), "--git-dir", str(bare), "show", object_name],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CustomizationServiceError(
            "tenant_repository_unavailable", 503,
            diagnostic_code="git_show_failed", cause=exc,
        ) from exc
    return result.stdout


_UI_SAVE_CSX_RE = re.compile(r"^[a-z0-9][a-z0-9-]*\.csx$")
_UI_SAVE_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_UI_SAVE_NULL_SHA = "0" * 40
_GIT_SAFE_ENV_KEYS = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "LANG", "LC_ALL")


def _git_bytes(
    bare: Path,
    *args: str,
    input_bytes: bytes | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> bytes:
    env = None
    if extra_env is not None:
        env = {key: value for key, value in os.environ.items() if key in _GIT_SAFE_ENV_KEYS}
        env.update(extra_env)
    try:
        result = subprocess.run(
            ["git", *_git_trust(bare), "--git-dir", str(bare), *args],
            check=True,
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CustomizationServiceError(
            "tenant_repository_unavailable", 503,
            diagnostic_code="git_failed", cause=exc,
        ) from exc
    return result.stdout


def _git_hash_object(bare: Path, data: bytes) -> str:
    oid = _git_bytes(bare, "hash-object", "-w", "--stdin", input_bytes=data).decode("ascii").strip()
    if not _UI_SAVE_SHA40_RE.fullmatch(oid):
        raise CustomizationServiceError("tenant_repository_unavailable", 503, diagnostic_code="git_failed")
    return oid


def _git_mktree(bare: Path, entries: list[tuple[str, str, str, str]]) -> str:
    payload = b"".join(
        f"{mode} {obj_type} {oid}\t{name}\0".encode("utf-8")
        for mode, obj_type, oid, name in entries
    )
    oid = _git_bytes(bare, "mktree", "-z", input_bytes=payload).decode("ascii").strip()
    if not _UI_SAVE_SHA40_RE.fullmatch(oid):
        raise CustomizationServiceError("tenant_repository_unavailable", 503, diagnostic_code="git_failed")
    return oid


def _git_ls_tree_entries(bare: Path, treeish: str) -> list[tuple[str, str, str, str]]:
    raw = _git_bytes(bare, "ls-tree", "-z", treeish)
    entries: list[tuple[str, str, str, str]] = []
    for record in raw.split(b"\0"):
        if not record:
            continue
        meta_bytes, sep, name_bytes = record.partition(b"\t")
        if not sep:
            raise CustomizationServiceError("tenant_repository_unavailable", 503, diagnostic_code="git_failed")
        parts = meta_bytes.decode("ascii").split(" ")
        if len(parts) != 3:
            raise CustomizationServiceError("tenant_repository_unavailable", 503, diagnostic_code="git_failed")
        entries.append((parts[0], parts[1], parts[2], name_bytes.decode("utf-8")))
    return entries


def _git_splice_package_tree(
    bare: Path, *, base_commit: str, root_dir: str, tool_name: str, pkg_tree_oid: str,
) -> str:
    root_kind = _git_object_types(bare, [f"{base_commit}:{root_dir}"])[0]
    if root_kind == "tree":
        root_entries = [
            entry for entry in _git_ls_tree_entries(bare, f"{base_commit}:{root_dir}")
            if entry[3] != tool_name
        ]
    elif root_kind is None:
        root_entries = []
    else:
        raise CustomizationServiceError("invalid_staged_paths", 422)
    root_entries.append(("040000", "tree", pkg_tree_oid, tool_name))
    new_root_dir_oid = _git_mktree(bare, root_entries)
    top_entries = [
        entry for entry in _git_ls_tree_entries(bare, base_commit)
        if entry[3] != root_dir
    ]
    top_entries.append(("040000", "tree", new_root_dir_oid, root_dir))
    return _git_mktree(bare, top_entries)


def _git_commit_tree(
    bare: Path, *, tree_oid: str, parent_commit: str, message: str,
) -> str:
    oid = _git_bytes(
        bare,
        "-c", "commit.gpgsign=false",
        "commit-tree", tree_oid, "-p", parent_commit, "-m", message,
        extra_env={
            "GIT_AUTHOR_NAME": "Leaf Studio UI Editor",
            "GIT_AUTHOR_EMAIL": "ui-editor@leaf.internal",
            "GIT_COMMITTER_NAME": "Leaf Studio UI Editor",
            "GIT_COMMITTER_EMAIL": "ui-editor@leaf.internal",
        },
    ).decode("ascii").strip()
    if not _UI_SAVE_SHA40_RE.fullmatch(oid):
        raise CustomizationServiceError("tenant_repository_unavailable", 503, diagnostic_code="git_failed")
    return oid


def _git_delete_ref_best_effort(bare: Path, ref_name: str, expected_oid: str) -> None:
    try:
        _git_bytes(bare, "update-ref", "-d", ref_name, expected_oid)
    except Exception:  # noqa: BLE001 - best-effort cleanup of an unreferenced commit
        pass


def _build_ui_save_package_tree(
    bare: Path,
    *,
    parent_code_blobs: Mapping[str, tuple[str, str]],
    parent_files: Mapping[str, bytes],
    new_tool_json_bytes: bytes,
) -> str:
    """Build a CAD package tree reusing parent code blob OIDs verbatim."""
    tool_json_oid = _git_hash_object(bare, new_tool_json_bytes)
    pkg_entries: list[tuple[str, str, str, str]] = [("100644", "blob", tool_json_oid, "tool.json")]
    lib_entries: list[tuple[str, str, str, str]] = []
    for rel, raw_bytes in sorted(parent_files.items()):
        if rel == "tool.json":
            continue
        if rel == "main.csx":
            mode, oid = (
                parent_code_blobs[rel]
                if rel in parent_code_blobs
                else ("100644", _git_hash_object(bare, raw_bytes))
            )
            pkg_entries.append((mode, "blob", oid, "main.csx"))
        elif rel.startswith("lib/") and rel.count("/") == 1 and _UI_SAVE_CSX_RE.fullmatch(rel[4:]):
            mode, oid = (
                parent_code_blobs[rel]
                if rel in parent_code_blobs
                else ("100644", _git_hash_object(bare, raw_bytes))
            )
            lib_entries.append((mode, "blob", oid, rel[4:]))
        else:
            raise CustomizationServiceError("invalid_staged_paths", 422)
    if lib_entries:
        lib_tree_oid = _git_mktree(bare, lib_entries)
        pkg_entries.append(("040000", "tree", lib_tree_oid, "lib"))
    return _git_mktree(bare, pkg_entries)


def _base_descends_by_fixture_backfill(bare: Path, catalog_commit: str, base: str) -> bool:
    # A base past the effective catalog only by verified fixture-backfill additions
    # is not stale; anything else fails closed.
    if base == catalog_commit:
        return True
    if any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value)
           for value in (catalog_commit, base)):
        return False
    try:
        fixture_name = os.environ.get("LEAF_TENANT_FIXTURE", "")
        if not fixture_name:
            return False
        fixture = Path(fixture_name).resolve(strict=True)
        if not fixture.is_dir():
            return False
        _git(bare, "merge-base", "--is-ancestor", catalog_commit, base)
        commits = _git(bare, "rev-list", "--reverse", "--max-count=9",
                       f"{catalog_commit}..{base}").splitlines()
        if not 1 <= len(commits) <= 8:
            return False
        for commit in commits:
            parents = _git(bare, "rev-list", "--parents", "-n", "1", commit).split()
            if len(parents) != 2:
                return False
            subject = _git(bare, "show", "-s", "--format=%s", commit, strip=False)
            if subject != "fixture backfill: add missing tenant fixture files\n":
                return False
            changes = _git(
                bare, "diff-tree", "-r", "--no-commit-id", "--no-renames",
                "--name-status", "-z", parents[1], commit, strip=False,
            ).split("\0")
            if changes[-1] != "" or len(changes) < 3 or len(changes) % 2 != 1:
                return False
            for status, path in zip(changes[0:-1:2], changes[1:-1:2]):
                if status != "A":
                    return False
                source = (fixture / path).resolve(strict=True)
                source.relative_to(fixture)
                if not source.is_file():
                    return False
                object_name = f"{commit}:{path}"
                if (_git(bare, "cat-file", "-t", object_name) != "blob"
                        or _git(bare, "rev-parse", object_name)
                        != _git(bare, "hash-object", "--no-filters", "--", str(source))):
                    return False
        return True
    except (RuntimeError, OSError, ValueError,
            subprocess.SubprocessError):
        return False


_REBASED_PIN_CACHE_MAX = 1024
_REBASED_PIN_LOCK = threading.Lock()
_REBASED_PIN_VERIFIED: set[tuple[str, ...]] = set()
_ADDITION_ROOTS = frozenset({"tools", "branch-tools", "archicad-tools", "revit-tools"})
# Bound on the files one replayed addition may carry; fails closed above it.
_ADDITION_MAX_PATHS = 512
_SHA1 = re.compile(r"[0-9a-f]{40}")


class _NotAnAddition(ValueError):
    """A change, commit or registry that is not one replayable tool addition."""


def _registry_at(bare: Path, commit: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """(registry minus tools, rows by name) at one commit; duplicate keys or names fail."""
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise _NotAnAddition("duplicate registry key")
            result[key] = value
        return result

    def constant(_value):
        raise _NotAnAddition("non-finite registry value")

    registry = json.loads(_git_blob(bare, f"{commit}:registry.json"),
                          object_pairs_hook=pairs, parse_constant=constant)
    if not isinstance(registry, dict) or not isinstance(registry.get("tools"), list):
        raise _NotAnAddition("invalid registry")
    rows: dict[str, Any] = {}
    for row in registry["tools"]:
        name = row.get("name") if isinstance(row, dict) else None
        if not isinstance(name, str) or name in rows:
            raise _NotAnAddition("invalid registry rows")
        rows[name] = row
    return {key: value for key, value in registry.items() if key != "tools"}, rows


def _addition_shape(bare: Path, before: str, after: str) -> tuple[str, tuple[str, ...], str, Any]:
    """The create policy for before..after: (tool root, added paths, row name, row).

    Files added under exactly one tool root plus a registry.json edit that adds
    exactly that one row by name and changes nothing else; anything else raises.
    """
    fields = _git(bare, "diff-tree", "-r", "--no-commit-id", "--no-renames",
                  "--name-status", "-z", before, after, strip=False).split("\0")
    if (fields.pop() != "" or len(fields) % 2 or len(fields) < 4
            or len(fields) > 2 * _ADDITION_MAX_PATHS):
        raise _NotAnAddition("not a single tool addition")
    roots: set[str] = set()
    paths: list[str] = []
    registry_edited = False
    for status, path in zip(fields[0::2], fields[1::2]):
        if path == "registry.json":
            if status != "M":
                raise _NotAnAddition("registry edit is not a modification")
            registry_edited = True
            continue
        parts = path.split("/")
        if status != "A" or len(parts) < 3 or parts[0] not in _ADDITION_ROOTS or not parts[1]:
            raise _NotAnAddition("change touches files outside one added tool")
        roots.add(f"{parts[0]}/{parts[1]}")
        paths.append(path)
    if not registry_edited or len(roots) != 1:
        raise _NotAnAddition("not a single tool addition")
    before_header, before_rows = _registry_at(bare, before)
    after_header, after_rows = _registry_at(bare, after)
    added = set(after_rows) - set(before_rows)
    if (before_header != after_header or len(added) != 1
            or set(after_rows) != set(before_rows) | added
            or any(after_rows[name] != row for name, row in before_rows.items())):
        raise _NotAnAddition("registry edit is not one added row")
    name = added.pop()
    return roots.pop(), tuple(sorted(paths)), name, after_rows[name]


def _git_said_no(exc: BaseException) -> bool:
    """A git predicate (merge-base --is-ancestor) answered false: exit 1, not a failure to run."""
    cause = exc.__cause__
    return isinstance(cause, subprocess.CalledProcessError) and cause.returncode == 1


def _addition_rebase_tool(bare: Path, base: str, staged: str, onto: str, *, strict: bool = False) -> str | None:
    """The added tool's name when the create base..staged can be replayed onto `onto`.

    `onto` (a later catalog commit) must descend from base, must not already list
    the tool's name, and no commit in base..onto may touch the tool's root. Reads
    only. Fails closed (None) on anything malformed or unreadable. With strict, a
    repository that cannot be read raises tenant_repository_unavailable (503,
    retryable) instead, and None means only a determinate answer: not an ancestor,
    not one addition, a name already listed, or a path overlap.
    """
    if any(not isinstance(value, str) or not _SHA1.fullmatch(value) for value in (base, staged, onto)):
        return None
    if base == onto:
        return None
    try:
        for descendant in (onto, staged):
            try:
                _git(bare, "merge-base", "--is-ancestor", base, descendant)
            except CustomizationServiceError as exc:
                if _git_said_no(exc):
                    return None
                raise
        root, _paths, name, _row = _addition_shape(bare, base, staged)
        _header, onto_rows = _registry_at(bare, onto)
        if name in onto_rows:
            return None
        if _git(bare, "diff", "--name-only", "--no-renames", "-z", base, onto, "--", root, strip=False):
            return None
        return name
    except CustomizationServiceError:
        if strict:
            raise
        return None
    except (ValueError, TypeError, KeyError, RecursionError):
        # Content of immutable commits that is not one replayable addition
        # (_NotAnAddition, a malformed registry): a determinate no.
        return None
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        if strict:
            raise CustomizationServiceError(
                "tenant_repository_unavailable", 503, diagnostic_code="git_failed", cause=exc,
            ) from exc
        return None


def _rebased_publication_digest(bare: Path, base: str, staged: str, commit: str) -> tuple[str, str] | None:
    """(onto, registry digest) when `commit` is exactly the create base..staged replayed onto its parent.

    The commit's only parent is the catalog it was built on; its diff from that
    parent is the same added tool files with identical blobs, and its registry is
    the parent's registry plus the staged row by name (row content identical).
    Fails closed (None).
    """
    if any(not isinstance(value, str) or not _SHA1.fullmatch(value) for value in (base, staged, commit)):
        return None
    try:
        parents = _git(bare, "rev-list", "--parents", "-n", "1", commit).split()
        if len(parents) != 2 or parents[0] != commit:
            return None
        onto = parents[1]
        name = _addition_rebase_tool(bare, base, staged, onto)
        if name is None:
            return None
        root, paths, staged_name, staged_row = _addition_shape(bare, base, staged)
        replayed_root, replayed_paths, replayed_name, replayed_row = _addition_shape(bare, onto, commit)
        if ((replayed_root, replayed_paths, replayed_name) != (root, paths, staged_name)
                or replayed_row != staged_row):
            return None
        onto_header, _onto_rows = _registry_at(bare, onto)
        commit_header, _commit_rows = _registry_at(bare, commit)
        if onto_header != commit_header:
            return None
        if (_git(bare, "ls-tree", "-r", "-z", commit, "--", root, strip=False)
                != _git(bare, "ls-tree", "-r", "-z", staged, "--", root, strip=False)):
            return None
        return onto, hashlib.sha256(_git_blob(bare, f"{commit}:registry.json")).hexdigest()
    except (RuntimeError, OSError, ValueError, TypeError, KeyError, RecursionError,
            UnicodeDecodeError, subprocess.SubprocessError):
        return None


def _bare_repo(tenant_id: str) -> Path:
    tenant_id = _tenant_id(tenant_id)
    base = (
        os.environ.get("LEAF_TENANT_GIT_DIR", "").strip()
        or os.environ.get("LEAF_TENANT_BARE_BASE", "").strip()
    )
    if not base:
        raise CustomizationServiceError(
            "tenant_repository_unavailable", 503,
            diagnostic_code="git_dir_unset",
        )
    candidate = Path(base) / f"{tenant_id}.git"
    try:
        resolved_base = Path(base).resolve(strict=True)
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(resolved_base)
    except (OSError, ValueError) as exc:
        raise CustomizationServiceError(
            "tenant_repository_unavailable", 503,
            diagnostic_code="path_unresolvable", cause=exc,
        ) from exc
    if not (resolved / "HEAD").is_file():
        raise CustomizationServiceError(
            "tenant_repository_unavailable", 503, diagnostic_code="head_missing",
        )
    return resolved


def _ensure_bare_repo(tenant_id: str) -> Path:
    """Ask the harness to provision a first-time tenant repo, then verify it locally."""
    try:
        bare = _bare_repo(tenant_id)
        _git(bare, "rev-parse", "--verify", "refs/heads/main")
        return bare
    except CustomizationServiceError as exc:
        if exc.code != "tenant_repository_unavailable":
            raise
    url = os.environ.get("LEAF_AUTHOR_HARNESS_URL", "").rstrip("/")
    secret = os.environ.get("LEAF_HARNESS_SECRET", "").strip()
    if not url or not secret:
        # Configuration values never enter operator diagnostics.
        raise CustomizationServiceError(
            "tenant_repository_unavailable", 503,
            diagnostic_code="harness_unconfigured",
        )
    try:
        import requests
        response = requests.post(
            f"{url}/author/repository", timeout=30,
            headers={"X-Harness-Secret": secret},
            json={"tenant_id": tenant_id},
        )
        response.raise_for_status()
        body = response.json()
    except Exception as exc:
        raise CustomizationServiceError(
            "tenant_repository_unavailable", 503,
            diagnostic_code="harness_provision_failed", cause=exc,
        ) from exc
    if not isinstance(body, Mapping):
        raise CustomizationServiceError(
            "tenant_repository_unavailable", 503,
            diagnostic_code="provision_response_malformed",
        )
    if body.get("tenant_id") != tenant_id:
        raise CustomizationServiceError(
            "tenant_repository_unavailable", 503,
            diagnostic_code="provision_response_tenant_mismatch",
        )
    expected = body.get("base_commit")
    if (
        not isinstance(expected, str)
        or len(expected) != 40
        or any(char not in "0123456789abcdef" for char in expected)
    ):
        raise CustomizationServiceError(
            "tenant_repository_unavailable", 503,
            diagnostic_code="provision_response_commit_malformed",
        )

    # App and harness are separate NFS clients. EFS can retain a negative
    # directory entry for refs/heads/main after the harness creates it. Retry
    # only local verification, never the provisioning write, until the bounded
    # visibility window expires.
    last_cause = None
    for delay in _REPOSITORY_VISIBILITY_DELAYS:
        if delay:
            time.sleep(delay)
        try:
            bare = _bare_repo(tenant_id)
            observed = _git(bare, "rev-parse", "--verify", "refs/heads/main")
        except CustomizationServiceError as exc:
            if exc.code != "tenant_repository_unavailable":
                raise
            last_cause = exc.__cause__
            continue
        if observed == expected:
            return bare
        last_cause = None
    raise CustomizationServiceError(
        "tenant_repository_unavailable", 503,
        diagnostic_code="provision_ref_not_visible", cause=last_cause,
    )


def viewer_may_self_approve(tenant: Any, subject: Any) -> bool:
    """True only when the tenant allows self approval and THIS viewer's bound role is owner or reviewer.

    Read only and fail closed: any identity, binding or flag failure reads False. It grants
    nothing; decide_review re-checks eligibility on every decision.
    """
    if not isinstance(subject, str) or not subject:
        return False
    try:
        tenant_id = _tenant_id(tenant)
        if not customization_flags.self_approval_allowed(tenant_id):
            return False
        principal = deps.TenantContext(tenant_id, org_id=getattr(tenant, "org_id", None), subject=subject)
        return _binding(principal).role in {"owner", "reviewer"}
    except Exception:
        return False


def _binding(tenant: Any) -> TenantBinding:
    tenant_id = _tenant_id(tenant)
    if not deps.auth_live():
        raise CustomizationServiceError("customization_auth_required", 503)
    subject = getattr(tenant, "subject", None)
    if not subject:
        raise CustomizationServiceError("tenant_identity_binding_unavailable", 403)
    import trial_actor
    if trial_actor.is_trial_context(tenant):
        try:
            actor = trial_actor.resolve_trial_actor(tenant)
        except trial_actor.TrialActorRefused as exc:
            raise CustomizationServiceError("tenant_identity_binding_unavailable", 403) from exc
        except trial_actor.TrialActorUnavailable as exc:
            raise CustomizationServiceError(
                "tenant_identity_binding_unavailable", 503,
                diagnostic_code="binding_resolution_failed", cause=exc,
            ) from exc
        expected_org = str(getattr(tenant, "org_id", "") or tenant_id)
        if actor is None or str(actor.org_id) != expected_org:
            raise CustomizationServiceError("tenant_identity_binding_unavailable", 403)
        return TenantBinding(tenant_id, subject, actor.member_role, True)
    if os.environ.get("DATABASE_URL", "").strip():
        try:
            platform_store = platform_link.platform_store()
            from psycopg import Error as PostgresError
        except (ImportError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError(
                "tenant_identity_binding_unavailable", 503,
                diagnostic_code="platform_store_unavailable", cause=exc,
            ) from exc
        try:
            binding = platform_store.resolve_active_identity_binding("auth0", subject)
            if binding is None:
                raise CustomizationServiceError("tenant_identity_binding_unavailable", 403)
            expected_org = str(getattr(tenant, "org_id", "") or tenant_id)
            if str(binding.platform_tenant_id) != expected_org:
                raise CustomizationServiceError("tenant_identity_binding_unavailable", 403)
            role = platform_store.active_identity_role(
                binding.platform_tenant_id, binding.binding_id
            )
            return TenantBinding(tenant_id, subject, role, True)
        except CustomizationServiceError:
            raise
        except (PostgresError, OSError, RuntimeError, ValueError) as exc:
            raise CustomizationServiceError(
                "tenant_identity_binding_unavailable", 503,
                diagnostic_code="binding_resolution_failed", cause=exc,
            ) from exc
    if os.environ.get("LEAF_CUSTOMIZATION_ALLOW_STATIC_BINDINGS", "") == "1":
        raw = os.environ.get("LEAF_CUSTOMIZATION_TENANT_BINDINGS", "")
        try:
            record = json.loads(raw).get(tenant_id) if raw else None
        except json.JSONDecodeError:
            record = None
        if isinstance(record, dict) and record.get("subject") == subject:
            return TenantBinding(tenant_id, subject, record.get("role"), True)
    raise CustomizationServiceError("tenant_identity_binding_unavailable", 503)


class _StoreConfirmations:
    """Adapter preserving the authority module's atomic confirmation protocol."""
    def __init__(self, store: CustomizationRepository) -> None:
        self.store = store

    def put(self, confirmation_id: str, payload: dict[str, Any], signature: str) -> None:
        self.store.put_confirmation(confirmation_id=confirmation_id, payload=payload, signature=signature)

    def get(self, confirmation_id: str):
        result = self.store.get_confirmation(confirmation_id=confirmation_id)
        return None if result is None else SimpleNamespace(**result)

    def consume(self, confirmation_id: str, signature: str) -> bool:
        return self.store.consume_confirmation(confirmation_id=confirmation_id, signature=signature)


@dataclass
class CustomizationService:
    store: CustomizationRepository

    @classmethod
    def configured(cls) -> "CustomizationService":
        if customization_store_mode() == "postgres":
            if not os.environ.get("DATABASE_URL", "").strip():
                raise CustomizationServiceError(
                    "customization_database_url_required", 503
                )
            key = "postgres"
            with _configured_lock:
                cached = _configured_services.get(key)
                if cached is not None:
                    return cached
                store = PostgresCustomizationStore()
                store.initialize()
                service = cls(store)
                _configured_services[key] = service
                return service
        path = database_path()
        if _shared_sqlite_path(path):
            raise CustomizationServiceError(
                "customization_shared_sqlite_unsupported", 503
            )
        key = _canonical_database_key(path)
        with _configured_lock:
            cached = _configured_services.get(key)
            if cached is not None:
                return cached
            store = SQLiteCustomizationStore(path)
            store.initialize()
            service = cls(store)
            _configured_services[key] = service
            return service

    def _authority(self) -> CustomizationAuthority:
        secret_name = (
            "LEAF_CUSTOMIZATION_CONFIRMATION_KEY"
            if os.environ.get("LEAF_CUSTOMIZATION_CONFIRMATION_KEY", "").strip()
            else "LEAF_CUSTOMIZATION_CONFIRMATION_SECRET"
        )
        return CustomizationAuthority(
            HmacConfirmationSigner(_secret(secret_name)),
            confirmations=_StoreConfirmations(self.store),
        )

    def removal_authority(self, *, tenant: Any, tool_name: str) -> dict[str, Any]:
        """Project one immutable tenant-row removal authority tuple."""
        tenant_id = _tenant_id(tenant)
        if not isinstance(tool_name, str) or not re.fullmatch(
            r"[a-z0-9]+(?:-[a-z0-9]+)*", tool_name
        ):
            raise CustomizationServiceError("invalid_removal_request", 422)
        binding = _binding(tenant)
        if binding.role not in {"owner", "editor"}:
            raise CustomizationServiceError("tenant_role_denied", 403)
        current = self.store.get_effective_catalog(tenant_id=tenant_id)
        raw = _git_blob(_bare_repo(tenant_id), f"{current.catalog_commit}:registry.json")
        if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), current.catalog_digest):
            raise CustomizationServiceError("effective_catalog_digest_mismatch", 409)
        try:
            registry = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CustomizationServiceError("effective_catalog_malformed", 503) from exc
        if not isinstance(registry, dict) or not isinstance(registry.get("tools"), list):
            raise CustomizationServiceError("effective_catalog_malformed", 503)
        names = []
        for row in registry["tools"]:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                raise CustomizationServiceError("effective_catalog_malformed", 503)
            names.append(row["name"])
        row_count = names.count(tool_name)
        if row_count > 1:
            raise CustomizationServiceError("removal_target_ambiguous", 409)
        return {
            "contract": "leaf.customization-removal-authority.v1",
            "tool_name": tool_name,
            "effective_catalog_digest": current.catalog_digest,
            "target_row_count": row_count,
            "target_provenance": (
                "tenant_repo" if row_count == 1 else "operator_owned_engine_expected"
            ),
            "removal_authorized": row_count == 1,
        }

    @staticmethod
    def _release():
        policy = load_policy()
        configured = os.environ.get("LEAF_PLATFORM_RELEASE", "").strip()
        if configured:
            release = policy.releases.get(configured)
            if release is None:
                raise CustomizationServiceError("platform_release_not_declared", 503)
            return release
        if len(policy.releases) != 1:
            raise CustomizationServiceError("platform_release_ambiguous", 503)
        return next(iter(policy.releases.values()))

    def _author_stage_key(self, tenant_id: str, key: str, subject: str | None) -> str:
        """Prefer the author's reservation; reuse a legacy key only for its author."""
        if not isinstance(subject, str) or not subject.strip():
            raise CustomizationServiceError("tenant_identity_binding_unavailable", 403)
        scoped = "author-stage:" + hashlib.sha256(
            json.dumps([key, subject], separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        try:
            for candidate in (scoped, key):
                try:
                    prior = self.store.get_change_set_by_idempotency(
                        tenant_id=tenant_id, idempotency_key=candidate
                    )
                except ChangeSetNotFoundError:
                    continue
                if prior.author_subject == subject:
                    return candidate
                if candidate == scoped:
                    raise CustomizationServiceError(
                        "idempotency_replay", 409,
                        diagnostic_code="idempotency_subject_mismatch",
                    )
        except ToolRecordFieldError as exc:
            raise CustomizationServiceError("record_fields_invalid", 503) from exc
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            if isinstance(exc, CustomizationServiceError):
                raise
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc
        return scoped

    def _failed_retry_key(
        self, tenant_id: str, key: str, subject: str,
        authority_session_id: str | None, authority_turn_id: str | None,
        request_fingerprint: str, graph_input: Any, *, named_create_fingerprint: str | None = None,
    ) -> str:
        """Advance past failed reservations from earlier authority turns."""
        if not authority_session_id or not authority_turn_id:
            return key
        try:
            for _ in range(_FAILED_RETRY_MAX_HOPS):
                try:
                    prior = self.store.get_change_set_by_idempotency(
                        tenant_id=tenant_id, idempotency_key=key,
                    )
                except ChangeSetNotFoundError:
                    return key
                if prior.author_subject != subject:
                    raise CustomizationServiceError(
                        "idempotency_replay", 409,
                        diagnostic_code="idempotency_subject_mismatch",
                    )
                if prior.state is not ChangeState.FAILED:
                    return key
                # A retryable failure (provider blip, timeout, abandoned lease) in
                # this same turn is retried as a fresh attempt; a deterministic
                # one stays refused so a turn cannot loop on it.
                if (prior.authority_session_id, prior.authority_turn_id) == (
                    authority_session_id, authority_turn_id,
                ) and not prior.stage_error_retryable:
                    return key
                fingerprint = (named_create_fingerprint if prior.change_kind == "create" and named_create_fingerprint
                               else request_fingerprint)
                if (prior.request_fingerprint != fingerprint
                        or type(prior.request_graph_input) is not type(graph_input)
                        or prior.request_graph_input != graph_input):
                    return key
                key = _after_failed_key(key, prior.change_set_id)
        except ToolRecordFieldError as exc:
            raise CustomizationServiceError("record_fields_invalid", 503) from exc
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            if isinstance(exc, CustomizationServiceError):
                raise
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc
        raise CustomizationServiceError(
            "idempotency_replay", 409,
            diagnostic_code="idempotency_retry_chain_exhausted",
        )

    def _reserve_stage(self, **kwargs: Any) -> ChangeSet:
        try:
            predecessor_base_verified = False
            predecessor_id = kwargs.get("base_catalog_change_set_id")
            if predecessor_id is not None:
                predecessor = self._record_fields_change(kwargs["tenant_id"], predecessor_id)
                base = kwargs["base_commit"]
                predecessor_base_verified = (
                    base != predecessor.staged_commit
                    and _base_descends_by_fixture_backfill(
                        _bare_repo(kwargs["tenant_id"]), predecessor.staged_commit, base
                    )
                )
            change, _created = self.store.reserve_stage(
                **kwargs, predecessor_base_verified=predecessor_base_verified,
            )
            return change
        except RetryTargetInvalidError as exc:
            raise CustomizationServiceError("retry_target_invalid", 409) from exc
        except IdempotencyReplayError as exc:
            raise CustomizationServiceError(
                "idempotency_replay", 409,
                diagnostic_code=(
                    "idempotency_plan_spent" if str(exc) == "plan already reserved a change set"
                    else "idempotency_request_mismatch"
                ),
            ) from exc
        except (ChangeSetConflictError, ChangeSetNotFoundError) as exc:
            raise CustomizationServiceError("record_fields_predecessor_mismatch", 409) from exc
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("record_fields_write_failed", 503) from exc

    def _stage_admission_base(
        self, tenant_id: str, key: str, graph_input: Any, release: Any,
        *, check_harness: bool = False,
    ) -> tuple[str, str | None]:
        try:
            prior = self.store.get_change_set_by_idempotency(
                tenant_id=tenant_id, idempotency_key=key
            )
        except ChangeSetNotFoundError:
            prior = None
        except ToolRecordFieldError as exc:
            raise CustomizationServiceError("record_fields_invalid", 503) from exc
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc
        if prior is not None:
            if (type(graph_input) is not type(prior.request_graph_input)
                    or graph_input != prior.request_graph_input):
                raise CustomizationServiceError(
                    "idempotency_replay", 409,
                    diagnostic_code="idempotency_graph_input_mismatch",
                )
            return prior.base_commit, prior.base_catalog_change_set_id
        if graph_input is not None:
            validate_graph_input(graph_input)
        if check_harness and _harness_misconfigured():
            raise CustomizationServiceError("customization_harness_unavailable", 503)
        bare = _ensure_bare_repo(tenant_id)
        base = _git(bare, "rev-parse", "refs/heads/main")
        try:
            pin = self.store.get_effective_catalog(tenant_id=tenant_id)
        except ChangeSetNotFoundError:
            return base, None
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc
        predecessor = self._record_fields_change(tenant_id, pin.change_set_id)
        if (predecessor.request_graph_input is not None
                or predecessor.base_catalog_change_set_id is not None
                or predecessor.catalog_record_fields_json is not None):
            if (pin.tenant_id != tenant_id or predecessor.tenant_id != tenant_id
                    or predecessor.staged_commit != pin.catalog_commit
                    or not _base_descends_by_fixture_backfill(bare, pin.catalog_commit, base)
                    or predecessor.state not in {ChangeState.PUBLISHED, ChangeState.ROLLED_BACK}
                    or predecessor.catalog_digest != pin.catalog_digest
                    or predecessor.desired_platform_release != pin.effective_platform_release
                    or predecessor.workspace_contract_digest != pin.workspace_contract_digest
                    or pin.effective_platform_release != release.release_id
                    or pin.workspace_contract_digest != release.workspace_contract_sha256):
                raise CustomizationServiceError("record_fields_predecessor_mismatch", 409)
            self._verified_record_fields(predecessor, set())
            return base, predecessor.change_set_id
        return base, None

    def _record_fields_change(self, tenant_id: str, change_id: str) -> ChangeSet:
        try:
            return self.store.get_change_set(tenant_id=tenant_id, change_set_id=change_id)
        except (ChangeSetNotFoundError, ToolRecordFieldError) as exc:
            # A stored snapshot the store cannot parse is invalid metadata, never an unmapped error.
            raise CustomizationServiceError("record_fields_invalid", 503) from exc
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc

    def _record_fields_pin(self, tenant_id: str):
        try:
            return self.store.get_effective_catalog(tenant_id=tenant_id)
        except ChangeSetNotFoundError:
            return None
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc

    @staticmethod
    def _pin_identity(pin):
        if pin is None:
            return None
        return (
            pin.tenant_id, pin.change_set_id, pin.catalog_commit, pin.catalog_digest,
            pin.effective_platform_release, pin.workspace_contract_digest,
        )

    @staticmethod
    def _pin_matches_change(pin, change: ChangeSet) -> bool:
        return pin is not None and CustomizationService._pin_identity(pin) == (
            change.tenant_id, change.change_set_id, change.staged_commit,
            change.catalog_digest, change.desired_platform_release,
            change.workspace_contract_digest,
        )

    def _verify_record_fields_predecessor(self, change: ChangeSet) -> None:
        if (change.request_graph_input is None
                and change.base_catalog_change_set_id is None
                and change.catalog_record_fields_json is None):
            return
        pin = self._record_fields_pin(change.tenant_id)
        predecessor_id = change.base_catalog_change_set_id
        if predecessor_id is not None:
            predecessor = self._record_fields_change(change.tenant_id, predecessor_id)
            if not self._pin_matches_change(pin, predecessor):
                raise CustomizationServiceError("record_fields_predecessor_mismatch", 409)
        elif pin is not None:
            predecessor = self._record_fields_change(change.tenant_id, pin.change_set_id)
            if (predecessor.request_graph_input is not None
                    or predecessor.base_catalog_change_set_id is not None
                    or predecessor.catalog_record_fields_json is not None):
                raise CustomizationServiceError("record_fields_predecessor_mismatch", 409)

    @staticmethod
    def _record_fields_rows(change: ChangeSet, commit: str, digest: str | None = None) -> dict[str, Any]:
        try:
            raw = _git_blob(_bare_repo(change.tenant_id), f"{commit}:registry.json")
        except (CustomizationServiceError, OSError) as exc:
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc
        try:
            if digest is not None and hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError("metadata catalog digest mismatch")
            def pairs(items):
                result = {}
                for key, value in items:
                    if key in result:
                        raise ValueError("duplicate registry key")
                    result[key] = value
                return result
            def constant(_value):
                raise ValueError("non-finite registry value")
            registry = json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
            tools = registry["tools"]
            if not isinstance(tools, list):
                raise ValueError("invalid registry tools")
            rows = {row["name"]: row for row in tools}
            if len(rows) != len(tools) or any(
                not isinstance(name, str) or not isinstance(row, dict)
                for name, row in rows.items()
            ):
                raise ValueError("invalid registry rows")
            return rows
        except (ValueError, TypeError, KeyError, UnicodeDecodeError, RecursionError) as exc:
            raise CustomizationServiceError("record_fields_invalid", 503) from exc

    @staticmethod
    def _record_fields_binding(row: Mapping[str, Any], graph: str) -> dict[str, Any]:
        try:
            return {
                "version": row["version"], "graph_input": graph,
                "record_sha256": hashlib.sha256(json.dumps(
                    row, sort_keys=True, separators=(",", ":"),
                    ensure_ascii=True, allow_nan=False,
                ).encode("utf-8")).hexdigest(),
            }
        except (ValueError, TypeError, KeyError, RecursionError) as exc:
            raise CustomizationServiceError("record_fields_invalid", 503) from exc

    def _inherited_record_fields(self, change: ChangeSet, seen: set[str]) -> dict[str, Any]:
        predecessor_id = change.base_catalog_change_set_id
        if predecessor_id is None:
            return {}
        if predecessor_id in seen:
            raise CustomizationServiceError("record_fields_invalid", 503)
        predecessor = self._record_fields_change(change.tenant_id, predecessor_id)
        if (predecessor.tenant_id != change.tenant_id
                or (predecessor.staged_commit != change.base_commit
                    and not _base_descends_by_fixture_backfill(
                        _bare_repo(change.tenant_id), predecessor.staged_commit, change.base_commit))
                or predecessor.state not in {ChangeState.PUBLISHED, ChangeState.ROLLED_BACK}
                or predecessor.desired_platform_release != change.desired_platform_release
                or predecessor.workspace_contract_digest != change.workspace_contract_digest):
            raise CustomizationServiceError("record_fields_predecessor_mismatch", 409)
        snapshot = self._verified_record_fields(predecessor, seen)
        if snapshot is None:
            raise CustomizationServiceError("record_fields_invalid", 503)
        return dict(parse_catalog_record_fields_json(snapshot)["tools"])

    def _verified_record_fields(self, change: ChangeSet, seen: set[str]) -> str | None:
        try:
            stored = change.catalog_record_fields_json
            if stored is not None:
                stored = canonicalize_catalog_record_fields(parse_catalog_record_fields_json(stored))
            derived = self._derive_catalog_record_fields(change, _seen=seen)
            if stored != derived:
                raise CustomizationServiceError("record_fields_invalid", 503)
            return derived
        except ToolRecordFieldError as exc:
            raise CustomizationServiceError("record_fields_invalid", 503) from exc
        except RecursionError as exc:
            raise CustomizationServiceError("record_fields_invalid", 503) from exc
        except CustomizationServiceError as exc:
            if exc.code in {
                "graph_input_consumer_unsupported", "graph_input_unreserved",
                "record_fields_predecessor_mismatch",
            }:
                raise CustomizationServiceError("record_fields_invalid", 503) from exc
            raise

    def _derive_catalog_record_fields(
        self, change: ChangeSet, *, removal_target: str | None = None,
        _seen: set[str] | None = None,
    ) -> str | None:
        """Derive complete metadata from the frozen reservation and raw Git rows."""
        if (change.request_graph_input is None
                and change.base_catalog_change_set_id is None
                and change.catalog_record_fields_json is None):
            return None
        seen = set() if _seen is None else set(_seen)
        if change.change_set_id in seen:
            raise CustomizationServiceError("record_fields_invalid", 503)
        seen.add(change.change_set_id)
        try:
            if change.request_graph_input is not None:
                validate_graph_input(change.request_graph_input)
            inherited = self._inherited_record_fields(change, seen)
            rows = self._record_fields_rows(change, change.staged_commit or "", change.catalog_digest)
            base = self._record_fields_rows(change, change.base_commit)
            if change.tool_target in _CAD_PACKAGE_ROOTS:
                if change.request_graph_input is not None:
                    raise CustomizationServiceError("graph_input_consumer_unsupported", 422)
                if rows != base:
                    raise CustomizationServiceError("record_fields_invalid", 503)
                return canonicalize_catalog_record_fields({
                    "schema": "leaf.customization-record-fields.v1", "tools": inherited,
                })
            self._verify_raw_graph_declarations(change, base, rows, inherited)
            if removal_target is None:
                marker = self.store.get_removal_request(
                    tenant_id=change.tenant_id, change_set_id=change.change_set_id
                )
                removal_target = marker["target_tool_name"] if marker else None
            bindings = dict(inherited)
            if removal_target is not None:
                if (set(base) - set(rows) != {removal_target}
                        or set(rows) - set(base)
                        or any(rows[name] != base[name] for name in rows)):
                    raise CustomizationServiceError("record_fields_invalid", 503)
                bindings.pop(removal_target, None)
            else:
                if change.change_kind == "create":
                    added = set(rows) - set(base)
                    if len(added) != 1:
                        raise CustomizationServiceError("record_fields_invalid", 503)
                    target = next(iter(added))
                else:
                    target = change.target_tool_name
                graph = change.request_graph_input
                if graph is None and target in inherited:
                    graph = inherited[target]["graph_input"]
                if graph is not None:
                    if target not in rows:
                        raise CustomizationServiceError("record_fields_invalid", 503)
                    bindings[target] = self._record_fields_binding(rows[target], graph)
            for name, binding in bindings.items():
                if (name not in rows
                        or binding != self._record_fields_binding(rows[name], binding["graph_input"])):
                    raise CustomizationServiceError("record_fields_invalid", 503)
                if not reads_graph({**rows[name], "graph_input": binding["graph_input"]}):
                    raise CustomizationServiceError("graph_input_consumer_unsupported", 422)
            return canonicalize_catalog_record_fields({
                "schema": "leaf.customization-record-fields.v1", "tools": bindings,
            })
        except ToolRecordFieldError as exc:
            raise CustomizationServiceError("record_fields_invalid", 503) from exc
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            if isinstance(exc, CustomizationServiceError):
                raise
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc

    def stage(
        self, *, tenant: Any, description: str, mode: str,
        idempotency_key: str, target_tool_name: str | None = None,
        target: str | None = None,
        authority_session_id: str | None = None,
        authority_turn_id: str | None = None,
        graph_input: Any = None,
        budget_usd: Decimal | None = None,
        credential_grant: dict[str, Any] | None = None,
        plan_confirmation_id: str | None = None,
        retry_of_change_set_id: str | None = None,
        live_turn_async: bool = False,
        poll_change_set_id: str | None = None,
    ) -> dict[str, Any]:
        if budget_usd is not None:
            # Money path, fails closed: a budget is an exact finite Decimal > 0,
            # and only Studio authoring runs on the metered author runner.
            if (not isinstance(budget_usd, Decimal) or not budget_usd.is_finite()
                    or budget_usd <= 0):
                raise CustomizationServiceError("invalid_stage_request", 422)
        if credential_grant is not None and not isinstance(credential_grant, dict):
            raise CustomizationServiceError("invalid_stage_request", 422)
        if target in ("archicad", "revit"):
            if mode != "build":
                raise CustomizationServiceError(f"{target}_target_unavailable", 422)
            if graph_input is not None:
                raise CustomizationServiceError("graph_input_consumer_unsupported", 422)
        if target not in (None, "studio", "branch", "archicad", "revit"):
            raise CustomizationServiceError("invalid_target", 422)
        tenant_id = _tenant_id(tenant)
        # Live-turn async (harness back-edge, budgeted, bound to its authority
        # turn): the author job runs off the request thread and the same request
        # re-sent collects it, so no back-edge request outlives the edge proxy.
        live_key: tuple[str, ...] | None = None
        if (live_turn_async and budget_usd is not None
                and isinstance(idempotency_key, str) and idempotency_key
                and authority_session_id and authority_turn_id):
            live_key = (tenant_id, idempotency_key, authority_session_id, authority_turn_id)
            held = _LIVE_TURN_STAGES.take(live_key)
            if held is not None:
                return self._live_turn_outcome(tenant_id, held)
            if poll_change_set_id is not None:
                return self._live_turn_poll_miss(tenant_id, poll_change_set_id, authority_turn_id)
        elif poll_change_set_id is not None:
            raise CustomizationServiceError("invalid_stage_request", 422)
        plan_enabled = customization_flags.plan_mode_enabled(tenant_id)
        if plan_enabled and budget_usd is None:
            return self.enqueue_stage(
                tenant=tenant, description=description, mode=mode, idempotency_key=idempotency_key,
                target=target, target_tool_name=target_tool_name, graph_input=graph_input,
                authority_session_id=authority_session_id, authority_turn_id=authority_turn_id,
                **({"plan_confirmation_id": plan_confirmation_id}
                   if plan_confirmation_id is not None else {}),
                **({"retry_of_change_set_id": retry_of_change_set_id}
                   if retry_of_change_set_id is not None else {}),
            )
        if not enabled(5, tenant_id):
            raise CustomizationServiceError("customization_stage_disabled", 404)
        # A budgeted stage runs synchronously inside the active turn, never via
        # the async queue, so its spend settles before the turn does. Under plan
        # mode it binds to the consumed build plan exactly as enqueue_stage does.
        plan_fields: dict[str, Any] = {}
        plan_change_kind: str | None = None
        named_create_fingerprint = None
        if plan_enabled:
            from turn_runner import turn_plan_choice

            turn_choice = turn_plan_choice(tenant_id, authority_session_id, authority_turn_id)
            if agent_gate.author_plan_mode(tenant_id, authority_session_id, turn_choice):
                record = agent_gate.consumed_build_plan(
                    tenant_id, authority_session_id, authority_turn_id,
                    getattr(tenant, "subject", None), plan_confirmation_id,
                )
                if record is None:
                    raise CustomizationServiceError("plan_required", 409)
                plan = record["args"]["plan"]
                if ((target is not None and target != plan["target"])
                        or (target_tool_name is not None
                            and target_tool_name != plan.get("target_tool_name"))
                        or graph_input is not None):
                    raise CustomizationServiceError("plan_binding_mismatch", 422)
                target = plan["target"]
                plan_change_kind = plan["change_kind"]
                target_tool_name = plan.get("target_tool_name")
                description = build_plan.render_description(plan)
                plan_fields = {
                    "plan_confirmation_id": record["confirmation_id"],
                    "plan_digest": build_plan.plan_digest(plan),
                    "plan_json": build_plan.canonical_bytes(plan).decode("utf-8"),
                }
                gated_retry = record.get("retry_of_change_set_id")
                if gated_retry is not None and retry_of_change_set_id not in (None, gated_retry):
                    raise CustomizationServiceError("retry_target_invalid", 409)
                retry = gated_retry if gated_retry is not None else retry_of_change_set_id
                if retry is not None:
                    if not isinstance(retry, str):
                        raise CustomizationServiceError("retry_target_invalid", 409)
                    try:
                        plan_fields["retry_of_change_set_id"] = require_uuid(retry)
                    except ValueError as exc:
                        raise CustomizationServiceError("retry_target_invalid", 409) from exc
            elif target_tool_name is not None and isinstance(target_tool_name, str):
                named_create_fingerprint = _stage_request_fingerprint(
                    description, target, create_name=target_tool_name)
        elif target_tool_name is not None and target in _CAD_PACKAGE_ROOTS:
            named_create_fingerprint = _stage_request_fingerprint(
                description, target, create_name=target_tool_name)
        if mode != "build" or not isinstance(description, str) or not description.strip():
            raise CustomizationServiceError("invalid_stage_request", 422)
        if target_tool_name is not None:
            if (not isinstance(target_tool_name, str)
                    or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", target_tool_name)
                    or len(target_tool_name) > 64
                    or (target in ("archicad", "revit") and not _valid_cad_package_path(
                        f"{_CAD_PACKAGE_ROOTS[target]}/{target_tool_name}", target))
                    or (target in ("archicad", "revit") and len(target_tool_name) < 3)):
                raise CustomizationServiceError("invalid_stage_request", 422)
        authority_required = bool(
            os.environ.get("LEAF_TENANT_MCP_BROKER_URL", "").strip()
        )
        authority_values = (authority_session_id, authority_turn_id)
        if any(authority_values) != all(authority_values):
            raise CustomizationServiceError("invalid_stage_authority", 422)
        if authority_required and not all(authority_values):
            raise CustomizationServiceError("active_stage_authority_required", 409)
        for value in authority_values:
            if value is not None and not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", value
            ):
                raise CustomizationServiceError("invalid_stage_authority", 422)
        binding = _binding(tenant)
        tier = entitlements.resolve_tier(tenant)
        roles, elevated = entitlements.resolve_roles(tenant)
        if not entitlements.entitlements_for(tier, roles, elevated).get("build", False):
            raise CustomizationServiceError("builder_entitlement_missing", 403)
        self._authority().authorize_stage(
            binding=binding,
            builder_entitlement=BuilderEntitlement(tenant_id, binding.subject, True, True),
        )
        release = self._release()
        idempotency_key = self._author_stage_key(
            tenant_id, idempotency_key, binding.subject
        )
        if not plan_fields:
            idempotency_key = self._failed_retry_key(
                tenant_id, idempotency_key, binding.subject,
                authority_session_id, authority_turn_id,
                _stage_request_fingerprint(description, target), graph_input,
                **({"named_create_fingerprint": named_create_fingerprint}
                   if named_create_fingerprint is not None else {}),
            )
        base, predecessor = self._stage_admission_base(
            tenant_id, idempotency_key, graph_input, release
        )
        change_kind = plan_change_kind or ("revise" if target_tool_name else "create")
        create_name = None
        if (named_create_fingerprint is not None
                and not self._plan_off_revise_target_exists(
                    tenant_id, base, target, target_tool_name, idempotency_key)):
            # Same Plan-off named create as enqueue_stage: a name the tenant's
            # catalog does not hold stages as a create, never a missing revise.
            change_kind, create_name, target_tool_name = "create", target_tool_name, None
        elif target == "archicad" and change_kind != "create":
            raise CustomizationServiceError(f"{target}_create_only", 422)
        if target == "revit" and change_kind == "revise":
            self._revit_revision_base(tenant_id, target_tool_name)
        if target == "branch" and target_tool_name:
            self._branch_revision_base(tenant_id, base, target_tool_name)
        change = self._reserve_stage(
            tenant_id=tenant_id, idempotency_key=idempotency_key, base_commit=base,
            desired_platform_release=release.release_id,
            workspace_contract_digest=release.workspace_contract_sha256,
            author_subject=binding.subject or "", change_set_id=str(uuid4()),
            change_kind=change_kind,
            target_tool_name=target_tool_name,
            **({"create_tool_name": create_name} if create_name is not None else {}),
            **plan_fields,
            **({"tool_target": target} if target in _CAD_PACKAGE_ROOTS else {}),
            authority_session_id=authority_session_id,
            authority_turn_id=authority_turn_id,
            request_description=description,
            request_fingerprint=_stage_request_fingerprint(description, target, create_name=create_name),
            request_graph_input=graph_input,
            base_catalog_change_set_id=predecessor,
        )
        if change.state is ChangeState.STAGED:
            changed = self._verify_bound_stage_policy(change)
            # A durable replay spends nothing on the harness: report that
            # exactly, so a budgeted caller does not fail closed on the full cap.
            return self._receipt(
                change, changed=changed,
                **({"author_cost_usd": 0.0} if budget_usd is not None else {}),
            )
        if change.state not in (ChangeState.CREATED, ChangeState.STAGING):
            raise CustomizationServiceError("stage_not_available")
        # An unconfigured or misconfigured harness answers every attempt with
        # the same 503 without spending anything, so those deterministic
        # refusals must also come before the charge (_harness_stage re-checks
        # the URL and raises the identical error). It also runs before this
        # call takes the row, so a refusal here never leaves a leased row.
        if _harness_misconfigured():
            exc = CustomizationServiceError("customization_harness_unavailable", 503)
            exc.harness_not_called = True
            raise exc
        # One request, one author job. A fresh reservation enters STAGING already
        # leased to this synchronous caller in ONE atomic write, so the stage
        # worker never sees it unleased (2026-12-11: the worker dispatched this
        # same change set ~1 s after the live-turn dispatch, unbudgeted, and its
        # lease-held failure failed the real build). A replay of a row already in
        # STAGING runs only if it was never a synchronous build's and no live
        # lease holds it; anything else is refused at $0 and starts nothing, so
        # a running job's owner is the one charged and an abandoned synchronous
        # attempt is resolved only by the worker's reaper (to FAILED).
        sync_owner = f"{SYNC_STAGE_OWNER_PREFIX}{uuid4()}"
        if change.state is ChangeState.CREATED:
            claimed = self._claim_sync_stage(change, sync_owner, reserve=f"stage:{idempotency_key}")
        else:
            claimed = self._claim_sync_stage(change, sync_owner)
        if claimed is None:
            if self._release_abandoned_sync_stage(change):
                # The dead caller's row is FAILED now; the very next attempt runs.
                error = CustomizationServiceError("customization_stage_previous_attempt", 409)
                error.harness_not_called = True
                error.author_cost_usd = 0.0
                error.retry_now = True
                raise error
            raise self._stage_in_progress(change)
        change = claimed
        if live_key is not None:
            return self._start_live_turn_stage(
                live_key, change, sync_owner, tenant_id, tier, description,
                budget_usd=budget_usd, credential_grant=credential_grant,
            )
        try:
            # The daily authoring cap is charged HERE, at the last point before
            # authoring spends money, and never refunded. Everything deterministic
            # has already refused above — a disabled rollout, an invalid mode or
            # blank description, a missing binding, a tier without Build, a role
            # `authorize_stage` denies, an already-STAGED replay that returns its
            # durable receipt without calling the harness, and a harness this
            # deployment never configured — so none of those spends a slot. A retry
            # that DOES reach here re-invokes the harness and so counts again,
            # which is why the unit is an attempt and not a change-set row.
            author_quota.enforce(
                tenant_id, tier, authority_session_id=change.authority_session_id,
                tool_target=change.tool_target,
            )
            if budget_usd is None and credential_grant is None:
                body = self._harness_stage(tenant_id, description, change)
                return self._reconcile_staging(change, body)
            body = self._harness_stage(
                tenant_id, description, change,
                budget_usd=budget_usd, credential_grant=credential_grant,
            )
            return self._reconcile_staging(
                change, body, author_cost_usd=_author_cost_usd(body),
            )
        except BaseException as exc:
            # Never leave a failed synchronous stage for the worker: it would
            # author it again outside this turn's budget and credential.
            self._fail_sync_stage(change, sync_owner, exc)
            raise

    def _claim_sync_stage(
        self, change: ChangeSet, owner: str, *, reserve: str | None = None,
    ) -> ChangeSet | None:
        """This request's own lease on its row, or None when a live job already holds it.

        With ``reserve`` the CREATED row is moved to STAGING and leased in one
        transaction. The lease outlasts the harness call (its request timeout);
        a caller that dies leaves it to expire and the worker then fails the
        row instead of authoring it.
        """
        lease_s = min(_harness_stage_timeout_s() + 120.0, 3600.0)
        try:
            if reserve is not None:
                return self.store.stage_sync_reserved(
                    tenant_id=change.tenant_id, change_set_id=change.change_set_id,
                    expected_version=change.version, idempotency_key=reserve,
                    owner=owner, lease_seconds=lease_s,
                )
            return self.store.claim_sync_stage(
                tenant_id=change.tenant_id, change_set_id=change.change_set_id,
                owner=owner, lease_seconds=lease_s,
            )
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            error = CustomizationServiceError(
                "record_fields_write_failed", 503, cause=exc,
            )
            error.harness_not_called = True
            raise error from exc

    def _start_live_turn_stage(
        self, live_key: tuple[str, ...], change: ChangeSet, sync_owner: str,
        tenant_id: str, tier: Any, description: str, *,
        budget_usd: Decimal | None, credential_grant: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Charge, start the author job on a daemon thread, answer 202 at once.

        The row is already leased to ``sync_owner`` (no second job can start on
        it). The job thread fails its own row on any error, so a failed attempt
        releases the lease the moment it ends and the next attempt is admitted.
        """
        try:
            author_quota.enforce(
                tenant_id, tier, authority_session_id=change.authority_session_id,
                tool_target=change.tool_target,
            )
            if not _LIVE_TURN_STAGES.start(live_key, change.change_set_id):
                full = CustomizationServiceError("customization_stage_queue_full", 503)
                full.harness_not_called = True
                raise full

            def run() -> None:
                try:
                    body = self._harness_stage(
                        tenant_id, description, change,
                        budget_usd=budget_usd, credential_grant=credential_grant,
                    )
                    result = self._reconcile_staging(
                        change, body, author_cost_usd=_author_cost_usd(body),
                    )
                except BaseException as exc:  # noqa: BLE001 - recorded for the collecting request
                    self._fail_sync_stage(change, sync_owner, exc)
                    _LIVE_TURN_STAGES.finish(live_key, error=exc if isinstance(exc, Exception)
                                             else CustomizationServiceError("customization_stage_failed", 503))
                    if not isinstance(exc, Exception):
                        raise
                else:
                    _LIVE_TURN_STAGES.finish(live_key, result=result)

            worker = threading.Thread(
                target=run, name=f"live-turn-stage-{change.change_set_id[:8]}", daemon=True)
            try:
                worker.start()
            except BaseException:
                _LIVE_TURN_STAGES.forget(live_key)
                raise
        except BaseException as exc:
            self._fail_sync_stage(change, sync_owner, exc)
            raise
        _LOG.info("customization_stage_started: tenant=%s change_set=%s live_turn_async=1",
                  tenant_id, change.change_set_id)
        return {**self.stage_status_change(change), "live_turn_async": True}

    def _live_turn_outcome(self, tenant_id: str, held: Mapping[str, Any]) -> dict[str, Any]:
        """A registered live-turn job: its status while running, else its exact outcome once."""
        if not held["done"]:
            try:
                change = self.store.get_change_set(
                    tenant_id=tenant_id, change_set_id=held["change_set_id"])
            except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
                raise CustomizationServiceError("record_fields_read_failed", 503) from exc
            return {**self.stage_status_change(change), "live_turn_async": True}
        if held["error"] is not None:
            raise held["error"]
        return held["result"]

    def _live_turn_poll_miss(
        self, tenant_id: str, change_set_id: str, authority_turn_id: str,
    ) -> dict[str, Any]:
        """A poll for a job this process does not hold (another replica, a restart).

        Read from the durable row only and never start work. A STAGED receipt
        carries no ``author_cost_usd`` because this process never saw the spend,
        so the turn meter charges its cap (fails closed).
        """
        try:
            change_set_id = require_uuid(change_set_id)
        except ValueError as exc:
            raise CustomizationServiceError("invalid_stage_request", 422) from exc
        try:
            change = self.store.get_change_set(tenant_id=tenant_id, change_set_id=change_set_id)
        except ChangeSetNotFoundError as exc:
            raise CustomizationServiceError("stage_not_available", 404) from exc
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc
        if change.authority_turn_id != authority_turn_id:
            raise CustomizationServiceError("stage_not_available", 404)
        if change.state is ChangeState.STAGING:
            return {**self.stage_status_change(change), "live_turn_async": True}
        if change.state is ChangeState.STAGED:
            return self._receipt(change, changed=self._verify_bound_stage_policy(change))
        if change.state is ChangeState.FAILED:
            error = CustomizationServiceError(
                change.stage_error_code or "customization_stage_failed", 502)
            if change.stage_error_message:
                error.harness_reason = change.stage_error_message
            raise error
        raise CustomizationServiceError("stage_not_available", 409)

    def _release_abandoned_sync_stage(self, change: ChangeSet) -> bool:
        """FAIL this row now when a synchronous caller's lease on it has expired.

        Same terminal end the worker's reaper gives it, without waiting for the
        next worker tick, so a retry right after an abandoned attempt is admitted.
        A live lease (a job still running) is never touched.
        """
        from customization_store import SYNC_STAGE_ABANDONED, is_sync_stage_owner
        try:
            fresh = self.store.get_change_set(
                tenant_id=change.tenant_id, change_set_id=change.change_set_id)
            if (fresh.state is not ChangeState.STAGING
                    or not is_sync_stage_owner(fresh.stage_lease_owner)
                    or (fresh.stage_lease_expires_at or 0) > int(time.time() * 1000)):
                return False
            failed = self.store.fail_stage_claim(
                tenant_id=fresh.tenant_id, change_set_id=fresh.change_set_id,
                owner=fresh.stage_lease_owner, reason_code=SYNC_STAGE_ABANDONED, retryable=True,
            )
        except Exception as exc:  # noqa: BLE001 - the refusal stands either way
            _LOG.warning("customization_sync_stage_release_failed: change_set=%s exception=%s",
                         change.change_set_id, type(exc).__name__)
            return False
        if failed is None:
            return False
        _LOG.warning("customization_stage_failed: tenant=%s change_set=%s code=%s sync=1",
                     failed.tenant_id, failed.change_set_id, SYNC_STAGE_ABANDONED)
        finish_stage_authority_for_change(failed)
        return True

    def _stage_in_progress(self, change: ChangeSet) -> CustomizationServiceError:
        """A second request for a change set another job owns.

        Option (b): refused before the harness and the quota, $0, nothing
        started. Never a free attach: the running job's owner pays for it. A
        row a synchronous build owned (live or expired) gets its own code.
        """
        from customization_store import is_sync_stage_owner
        try:
            fresh = self.store.get_change_set(
                tenant_id=change.tenant_id, change_set_id=change.change_set_id)
            previous_sync = is_sync_stage_owner(fresh.stage_lease_owner)
        except Exception:  # noqa: BLE001 - the refusal stands either way
            previous_sync = False
        code = "customization_stage_previous_attempt" if previous_sync else "customization_stage_in_progress"
        error = CustomizationServiceError(code, 409)
        error.harness_not_called = True
        error.author_cost_usd = 0.0
        # The running attempt's status URL, so a caller can wait on it instead of failing.
        error.change_set_id = change.change_set_id
        error.poll_url = f"/api/author/stages/{change.change_set_id}"
        return error

    def _fail_sync_stage(self, change: ChangeSet, owner: str, exc: BaseException) -> None:
        """Fail this caller's own row (best effort) with the real reason.

        Only the synchronous owner's STAGING row is touched: a row the harness
        callback already staged, or one another owner holds, is left alone.
        """
        try:
            if isinstance(exc, CustomizationServiceError):
                code = exc.code
                retryable = (exc.status_code >= 500
                             or exc.code in {"customization_tenant_repo_busy",
                                             "customization_stage_base_mismatch"})
            elif isinstance(exc, author_quota.AuthorQuotaExceeded):
                code, retryable = "author_quota_exceeded", True
            else:
                code, retryable = "customization_stage_failed", True
            reason = getattr(exc, "harness_reason", None)
            failed = self.store.fail_stage_claim(
                tenant_id=change.tenant_id, change_set_id=change.change_set_id,
                owner=owner, reason_code=code, retryable=retryable,
                reason_message=reason[:500] if isinstance(reason, str) and reason else None,
            )
            if failed is not None:
                _LOG.warning("customization_stage_failed: tenant=%s change_set=%s code=%s sync=1",
                             change.tenant_id, change.change_set_id, code)
                finish_stage_authority_for_change(failed)
        except Exception as cleanup:  # noqa: BLE001 - the caller's own error wins
            _LOG.warning("customization_sync_stage_fail_failed: change_set=%s exception=%s",
                         change.change_set_id, type(cleanup).__name__)

    def enqueue_stage(
        self, *, tenant: Any, description: str, mode: str,
        idempotency_key: str, target_tool_name: str | None = None,
        target: str | None = None,
        authority_session_id: str | None = None,
        authority_turn_id: str | None = None,
        graph_input: Any = None,
        plan_confirmation_id: str | None = None,
        retry_of_change_set_id: str | None = None,
    ) -> dict[str, Any]:
        """Reserve and charge one exact stage request without calling the harness."""
        if target not in (None, "studio", "branch", "archicad", "revit"):
            raise CustomizationServiceError("invalid_target", 422)
        tenant_id = _tenant_id(tenant)
        if not enabled(5, tenant_id):
            raise CustomizationServiceError("customization_stage_disabled", 404)
        plan_fields = {}
        planned_tool_name = None
        plan_applied = False
        change_kind = "revise" if target_tool_name else "create"
        # The authority turn is app-owned. A choice in the stage request body
        # cannot relax the plan requirement.
        from turn_runner import turn_plan_choice

        turn_choice = turn_plan_choice(tenant_id, authority_session_id, authority_turn_id)
        if agent_gate.author_plan_mode(tenant_id, authority_session_id, turn_choice):
            plan_applied = True
            record = agent_gate.consumed_build_plan(
                tenant_id, authority_session_id, authority_turn_id,
                getattr(tenant, "subject", None), plan_confirmation_id,
            )
            if record is None:
                raise CustomizationServiceError("plan_required", 409)
            plan = record["args"]["plan"]
            if ((target is not None and target != plan["target"])
                    or (target_tool_name is not None and target_tool_name != plan.get("target_tool_name"))
                    or graph_input is not None):
                raise CustomizationServiceError("plan_binding_mismatch", 422)
            target = plan["target"]
            change_kind = plan["change_kind"]
            target_tool_name = plan.get("target_tool_name")
            planned_tool_name = plan["tool_name"]
            description = build_plan.render_description(plan)
            plan_fields = {
                "plan_confirmation_id": record["confirmation_id"],
                "plan_digest": build_plan.plan_digest(plan),
                "plan_json": build_plan.canonical_bytes(plan).decode("utf-8"),
            }
            gated_retry = record.get("retry_of_change_set_id")
            if gated_retry is not None and retry_of_change_set_id not in (None, gated_retry):
                raise CustomizationServiceError("retry_target_invalid", 409)
            retry = gated_retry if gated_retry is not None else retry_of_change_set_id
            if retry is not None:
                if not isinstance(retry, str):
                    raise CustomizationServiceError("retry_target_invalid", 409)
                try:
                    plan_fields["retry_of_change_set_id"] = require_uuid(retry)
                except ValueError as exc:
                    raise CustomizationServiceError("retry_target_invalid", 409) from exc
        if target in ("archicad", "revit"):
            if mode != "build":
                raise CustomizationServiceError(f"{target}_target_unavailable", 422)
            if graph_input is not None:
                raise CustomizationServiceError("graph_input_consumer_unsupported", 422)
        if (mode != "build" or not isinstance(description, str)
                or not description.strip() or (not plan_fields and len(description) > 8000)):
            raise CustomizationServiceError("invalid_stage_request", 422)
        if target_tool_name is not None and (
            not isinstance(target_tool_name, str)
            or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", target_tool_name)
            or len(target_tool_name) > 64
            or (target in ("archicad", "revit") and not _valid_cad_package_path(
                f"{_CAD_PACKAGE_ROOTS[target]}/{target_tool_name}", target
            ))
            or (target in ("archicad", "revit") and len(target_tool_name) < 3)
        ):
            raise CustomizationServiceError("invalid_stage_request", 422)
        authority_required = bool(
            os.environ.get("LEAF_TENANT_MCP_BROKER_URL", "").strip()
        )
        authority_values = (authority_session_id, authority_turn_id)
        if any(authority_values) != all(authority_values):
            raise CustomizationServiceError("invalid_stage_authority", 422)
        if authority_required and not all(authority_values):
            raise CustomizationServiceError("active_stage_authority_required", 409)
        for value in authority_values:
            if value is not None and not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", value
            ):
                raise CustomizationServiceError("invalid_stage_authority", 422)
        binding = _binding(tenant)
        tier = entitlements.resolve_tier(tenant)
        roles, elevated = entitlements.resolve_roles(tenant)
        if not entitlements.entitlements_for(tier, roles, elevated).get("build", False):
            raise CustomizationServiceError("builder_entitlement_missing", 403)
        self._authority().authorize_stage(
            binding=binding,
            builder_entitlement=BuilderEntitlement(
                tenant_id, binding.subject, True, True
            ),
        )
        release = self._release()
        idempotency_key = self._author_stage_key(
            tenant_id, idempotency_key, binding.subject
        )
        named_create_fingerprint = None
        if (not plan_applied and target_tool_name is not None
                and (target in _CAD_PACKAGE_ROOTS or customization_flags.plan_mode_enabled(tenant_id))):
            named_create_fingerprint = _stage_request_fingerprint(description, target, create_name=target_tool_name)
        if not plan_fields:
            idempotency_key = self._failed_retry_key(
                tenant_id, idempotency_key, binding.subject,
                authority_session_id, authority_turn_id,
                _stage_request_fingerprint(description, target), graph_input,
                named_create_fingerprint=named_create_fingerprint,
            )
        base, predecessor = self._stage_admission_base(
            tenant_id, idempotency_key, graph_input, release,
            check_harness=True,
        )
        create_name = None
        if (named_create_fingerprint is not None
                and not self._plan_off_revise_target_exists(
                    tenant_id, base, target, target_tool_name, idempotency_key)):
            # A Plan-off build names its tool in target_tool_name whether or not the
            # tool exists. A name the tenant's catalog does not hold is a NEW tool:
            # stage it as the same create a Plan-on create stages, never as a revise
            # of a missing tool (which the harness fails at once).
            _LOG.info("plan_off_stage_named_create: tenant_id=%s target=%s",
                      tenant_id, target or "studio")
            change_kind, create_name, target_tool_name = "create", target_tool_name, None
        elif target == "archicad" and change_kind != "create":
            raise CustomizationServiceError(f"{target}_create_only", 422)
        elif target == "revit" and change_kind == "revise":
            self._revit_revision_base(tenant_id, target_tool_name)
        elif target == "branch" and target_tool_name:
            self._branch_revision_base(tenant_id, base, target_tool_name)
        elif (target == "branch" and change_kind == "create" and planned_tool_name is not None
              and self._planned_create_is_published(tenant_id, base, planned_tool_name, idempotency_key)):
            # R2-H: a planned create whose name is already published for this tenant
            # would stage the model's own version (usually 1.0.0) and lose to the
            # existing name/version at publish (branch_version_conflict). Build it as a
            # revision of the latest published version instead: the revision path
            # seeds that version and requires a strictly greater one, so the staged,
            # reviewed and published identities stay the same bytes.
            change_kind, target_tool_name = "revise", planned_tool_name
        limit = _stage_queue_limit()
        if limit > 0:
            # The cap is soft: concurrent admissions between this check and the
            # staging transition can exceed it by their number.
            try:
                try:
                    self.store.get_change_set_by_idempotency(
                        tenant_id=tenant_id, idempotency_key=idempotency_key
                    )
                except ChangeSetNotFoundError:
                    if self.store.stage_queue_depth() >= limit:
                        raise CustomizationServiceError("customization_stage_queue_full", 503)
            except ToolRecordFieldError as exc:
                raise CustomizationServiceError("record_fields_invalid", 503) from exc
            except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
                if isinstance(exc, CustomizationServiceError):
                    raise
                raise CustomizationServiceError("customization_stage_queue_unavailable", 503) from exc
        fingerprint = _stage_request_fingerprint(description, target, create_name=create_name)
        change = self._reserve_stage(
            tenant_id=tenant_id, idempotency_key=idempotency_key,
            base_commit=base, desired_platform_release=release.release_id,
            workspace_contract_digest=release.workspace_contract_sha256,
            author_subject=binding.subject or "", change_set_id=str(uuid4()),
            change_kind=change_kind,
            target_tool_name=target_tool_name, request_description=description,
            **({"create_tool_name": create_name} if create_name is not None else {}),
            **plan_fields,
            **({"tool_target": target} if target in _CAD_PACKAGE_ROOTS else {}),
            request_fingerprint=fingerprint,
            request_graph_input=graph_input,
            base_catalog_change_set_id=predecessor,
            authority_session_id=authority_session_id,
            authority_turn_id=authority_turn_id,
        )
        if change.state is ChangeState.CREATED:
            try:
                author_quota.enforce(
                    tenant_id, tier, idempotency_key=change.change_set_id,
                    authority_session_id=change.authority_session_id, tool_target=change.tool_target,
                )
            except (author_quota.AuthorQuotaExceeded,
                    author_quota.AuthorQuotaStoreError):
                self.store.transition(
                    tenant_id=tenant_id, change_set_id=change.change_set_id,
                    next_state=ChangeState.FAILED,
                    expected_version=change.version,
                    idempotency_key=f"admission-failed:{idempotency_key}",
                    expected_state=ChangeState.CREATED,
                    reason_code="stage_admission_failed",
                )
                raise
            change = self.store.transition(
                tenant_id=tenant_id, change_set_id=change.change_set_id,
                next_state=ChangeState.STAGING,
                expected_version=change.version,
                idempotency_key=f"stage:{idempotency_key}",
                expected_state=ChangeState.CREATED,
            )
            import customization_stage_grants
            if customization_stage_grants.ttl_s() is not None:
                customization_stage_grants.issue(self, change)
        return self.stage_status_change(change)

    def stage_removal(
        self, *, tenant: Any, tool_name: str,
        expected_catalog_digest: str, idempotency_key: str,
    ) -> dict[str, Any]:
        """Stage deletion of one exact tenant row without widening catalog edits."""
        tenant_id = _tenant_id(tenant)
        if not enabled(6, tenant_id):
            raise CustomizationServiceError("customization_publish_disabled", 404)
        if (
            not isinstance(tool_name, str)
            or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", tool_name)
            or len(tool_name) > 64
            or not isinstance(expected_catalog_digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_catalog_digest)
        ):
            raise CustomizationServiceError("invalid_removal_request", 422)
        binding = _binding(tenant)
        if binding.role not in {"owner", "editor"}:
            raise CustomizationServiceError("tenant_role_denied", 403)
        current = self._record_fields_pin(tenant_id)
        if current is None:
            raise ChangeSetNotFoundError("no effective catalog")
        if not hmac.compare_digest(current.catalog_digest, expected_catalog_digest):
            raise CustomizationServiceError("effective_catalog_digest_mismatch", 409)
        idempotency_key = self._author_stage_key(
            tenant_id, idempotency_key, binding.subject
        )
        try:
            change = self.store.get_change_set_by_idempotency(
                tenant_id=tenant_id, idempotency_key=idempotency_key
            )
        except ChangeSetNotFoundError:
            predecessor = self._record_fields_change(tenant_id, current.change_set_id)
            if (predecessor.request_graph_input is not None
                    or predecessor.base_catalog_change_set_id is not None
                    or predecessor.catalog_record_fields_json is not None):
                self._verify_catalog(tenant_id, current.catalog_commit, current.catalog_digest)
                self._verified_record_fields(predecessor, set())
            if not self._pin_is_change(current, predecessor):
                raise CustomizationServiceError("record_fields_predecessor_mismatch", 409)
            change = self.store.create_change_set(
                tenant_id=tenant_id, idempotency_key=idempotency_key,
                base_commit=current.catalog_commit,
                desired_platform_release=current.effective_platform_release,
                workspace_contract_digest=current.workspace_contract_digest,
                author_subject=binding.subject or "", change_set_id=str(uuid4()),
                change_kind="revise", target_tool_name=tool_name,
                base_catalog_change_set_id=(
                    predecessor.change_set_id
                    if predecessor.catalog_record_fields_json is not None else None
                ),
            )
        except ToolRecordFieldError as exc:
            raise CustomizationServiceError("record_fields_invalid", 503) from exc
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc
        self._verify_record_fields_predecessor(change)
        self.store.bind_removal_request(
            tenant_id=tenant_id, change_set_id=change.change_set_id,
            target_tool_name=tool_name,
            expected_catalog_digest=expected_catalog_digest,
        )
        if change.state is ChangeState.CREATED:
            change = self.store.transition(
                tenant_id=tenant_id, change_set_id=change.change_set_id,
                next_state=ChangeState.STAGING, expected_version=change.version,
                idempotency_key=f"remove:{idempotency_key}",
                expected_state=ChangeState.CREATED,
            )
        if change.state is ChangeState.STAGED:
            changed = self._verify_bound_stage_policy(change)
            removal = self.store.get_removal_request(
                tenant_id=tenant_id, change_set_id=change.change_set_id
            )
            return self._receipt(
                change,
                changed=changed,
                predecessor_change_set_id=removal["predecessor_change_set_id"],
                predecessor_catalog_commit=removal["predecessor_catalog_commit"],
                predecessor_catalog_digest=removal["predecessor_catalog_digest"],
            )
        if change.state is not ChangeState.STAGING:
            raise CustomizationServiceError("stage_not_available")
        body = self._harness_remove(change, expected_catalog_digest)
        receipt = self._validate_receipt(body.get("receipt", {}), change)
        proposed = replace(
            change, staged_commit=receipt["staged_commit"],
            catalog_digest=receipt["catalog_digest"],
        )
        self._verify_bound_stage_policy(proposed, body)
        snapshot = self._derive_catalog_record_fields(proposed, removal_target=tool_name)
        durable = self._record_fields_change(tenant_id, change.change_set_id)
        if durable.state is ChangeState.STAGING:
            try:
                durable = self.store.record_staged(
                    tenant_id=tenant_id, change_set_id=durable.change_set_id,
                    expected_version=durable.version,
                    idempotency_key=f"removed:{idempotency_key}",
                    staged_commit=receipt["staged_commit"],
                    catalog_digest=receipt["catalog_digest"],
                    platform_release=receipt["platform_release"],
                    workspace_contract_digest=receipt["workspace_contract_digest"],
                    catalog_record_fields_json=snapshot,
                )
            except ToolRecordFieldError as exc:
                raise CustomizationServiceError("record_fields_invalid", 503) from exc
            except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
                raise CustomizationServiceError("record_fields_write_failed", 503) from exc
        changed = self._verify_bound_stage_policy(durable)
        removal = self.store.get_removal_request(
            tenant_id=tenant_id, change_set_id=durable.change_set_id
        )
        return self._receipt(
            durable,
            changed=changed,
            predecessor_change_set_id=removal["predecessor_change_set_id"],
            predecessor_catalog_commit=removal["predecessor_catalog_commit"],
            predecessor_catalog_digest=removal["predecessor_catalog_digest"],
        )

    def _harness_remove(
        self, change: ChangeSet, expected_catalog_digest: str
    ) -> Mapping[str, Any]:
        url, secret = _harness_config()
        if not url:
            raise CustomizationServiceError("customization_harness_unavailable", 503)
        try:
            import requests
            response = requests.post(
                f"{url}/author/remove", timeout=_harness_stage_timeout_s(),
                headers={"X-Harness-Secret": secret},
                json={
                    "tenant_id": change.tenant_id,
                    "toolName": change.target_tool_name,
                    "expectedCatalogDigest": expected_catalog_digest,
                    "changeSetId": change.change_set_id,
                    "expectedBaseSha": change.base_commit,
                    "platformRelease": change.desired_platform_release,
                    "workspaceContractDigest": change.workspace_contract_digest,
                    "idempotencyKey": change.idempotency_key,
                },
            )
            response.raise_for_status()
            body = response.json()
        except Exception as exc:
            raise CustomizationServiceError(
                "customization_harness_unavailable", 503,
                diagnostic_code="harness_remove_failed", cause=exc,
            ) from exc
        if not isinstance(body, Mapping):
            raise CustomizationServiceError("invalid_staged_receipt", 502)
        return body

    def execute_stage(self, change: ChangeSet) -> dict[str, Any]:
        if change.state is not ChangeState.STAGING or not change.request_description:
            raise CustomizationServiceError("stage_not_available")
        return self._execute_staging(change, change.request_description)

    def dispatch_stage(self, change: ChangeSet) -> Mapping[str, Any]:
        if change.state is not ChangeState.STAGING or not change.request_description:
            raise CustomizationServiceError("stage_not_available")
        return self._harness_stage(
            change.tenant_id, change.request_description, change
        )

    def reconcile_stage_worker(
        self, change: ChangeSet, body: Mapping[str, Any], *,
        lease_owner: str, lease_attempt: int,
    ) -> dict[str, Any]:
        return self._reconcile_staging(
            change, body, lease_owner=lease_owner,
            lease_attempt=lease_attempt,
        )

    def _execute_staging(
        self, change: ChangeSet, description: str
    ) -> dict[str, Any]:
        tenant_id = change.tenant_id
        body = self._harness_stage(tenant_id, description, change)
        return self._reconcile_staging(change, body)

    def _reconcile_staging(
        self, change: ChangeSet, body: Mapping[str, Any], *,
        lease_owner: str | None = None,
        lease_attempt: int | None = None,
        author_cost_usd: float | None = None,
    ) -> dict[str, Any]:
        tenant_id = change.tenant_id
        raw_receipt = body.get("receipt")
        if not isinstance(raw_receipt, Mapping):
            raise CustomizationServiceError("invalid_staged_receipt", 502)
        receipt = self._validate_receipt(raw_receipt, change)
        try:
            durable = self.store.get_change_set(
                tenant_id=tenant_id, change_set_id=change.change_set_id
            )
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc
        change, changed = self._complete_stage(
            durable, receipt, body=body,
            lease_owner=lease_owner, lease_attempt=lease_attempt,
        )
        return self._receipt(
            change, changed=changed,
            tool=body.get("tool"), preview=body.get("preview"),
            model_id=self._telemetry_model_id(body),
            **({"author_cost_usd": float(author_cost_usd)}
               if author_cost_usd is not None else {}),
        )

    def _complete_stage(
        self, durable: ChangeSet, receipt: Mapping[str, Any], *,
        body: Mapping[str, Any] | None = None,
        compile_summary_json: str | None = None,
        lease_owner: str | None = None, lease_attempt: int | None = None,
    ) -> tuple[ChangeSet, tuple[str, ...]]:
        def agreement(winner: ChangeSet, snapshot: str | None) -> None:
            if lease_owner is not None and winner.stage_attempt != lease_attempt:
                raise CustomizationServiceError("record_fields_stage_conflict", 409)
            if self._raw_receipt(winner) != dict(receipt):
                raise CustomizationServiceError("staged_receipt_mismatch", 409)
            if self._verified_record_fields(winner, set()) != snapshot:
                raise CustomizationServiceError("idempotency_replay", 409)

        if lease_owner is not None and durable.stage_attempt != lease_attempt:
            raise CustomizationServiceError("record_fields_stage_conflict", 409)
        if durable.state is ChangeState.STAGED and self._raw_receipt(durable) != dict(receipt):
            raise CustomizationServiceError("staged_receipt_mismatch", 409)
        proposed = replace(
            durable, staged_commit=receipt["staged_commit"],
            catalog_digest=receipt["catalog_digest"],
        )
        policy_body = body
        if durable.state is ChangeState.STAGED and body is not None and body.get("tool") is None:
            policy_body = None
        try:
            self._verify_catalog(durable.tenant_id, receipt["staged_commit"], receipt["catalog_digest"])
            changed = self._verify_bound_stage_policy(
                proposed, {"receipt": receipt} if proposed.tool_target in _CAD_PACKAGE_ROOTS else policy_body
            )
        except CustomizationServiceError as exc:
            if (durable.tool_target in _CAD_PACKAGE_ROOTS and exc.code == "branch_package_invalid"
                    and durable.state is ChangeState.STAGING):
                # Both stores bound reason_message to 500 characters, below the
                # branch contract's 2000-character ceiling. Fail here so sync
                # calls and harness callbacks retain the same worker diagnostic.
                message = "; ".join(
                    f"{item['rule']} {item['path']}: {item['message']}"
                    for item in exc.failures
                )[:500]
                failed = self.store.fail_stage_claim(
                    tenant_id=durable.tenant_id, change_set_id=durable.change_set_id,
                    owner=lease_owner if lease_owner is not None else durable.stage_lease_owner,
                    reason_code=exc.code, retryable=False, reason_message=message or None,
                )
                if failed is not None:
                    finish_stage_authority_for_change(failed)
            if exc.code == "tenant_repository_unavailable" and (
                durable.request_graph_input is not None
                or durable.base_catalog_change_set_id is not None
                or durable.catalog_record_fields_json is not None
            ):
                raise CustomizationServiceError("record_fields_read_failed", 503) from exc
            raise
        snapshot = self._derive_catalog_record_fields(proposed)
        model_id = self._telemetry_model_id(body)
        if durable.state is ChangeState.STAGED:
            agreement(durable, snapshot)
            self._record_stage_model(durable, model_id, staged_commit=receipt["staged_commit"])
            finish_stage_authority_for_change(durable)
            return durable, changed
        if durable.state is not ChangeState.STAGING:
            raise CustomizationServiceError("record_fields_stage_conflict", 409)
        try:
            completed = self.store.record_staged(
                tenant_id=durable.tenant_id, change_set_id=durable.change_set_id,
                expected_version=durable.version,
                idempotency_key=f"staged:{durable.idempotency_key}",
                staged_commit=receipt["staged_commit"], catalog_digest=receipt["catalog_digest"],
                platform_release=receipt["platform_release"],
                workspace_contract_digest=receipt["workspace_contract_digest"],
                stage_lease_owner=lease_owner, stage_attempt=lease_attempt,
                catalog_record_fields_json=snapshot,
                compile_summary_json=compile_summary_json,
                **({"author_model": model_id} if model_id is not None else {}),
            )
        except (ChangeSetConflictError, InvalidTransitionError, IdempotencyReplayError) as exc:
            winner = self._record_fields_change(durable.tenant_id, durable.change_set_id)
            if winner.state is ChangeState.STAGED:
                agreement(winner, snapshot)
                self._record_stage_model(winner, model_id, staged_commit=receipt["staged_commit"])
                finish_stage_authority_for_change(winner)
                return winner, changed
            code = "idempotency_replay" if isinstance(exc, IdempotencyReplayError) else "record_fields_stage_conflict"
            raise CustomizationServiceError(code, 409) from exc
        except ToolRecordFieldError as exc:
            raise CustomizationServiceError("record_fields_invalid", 503) from exc
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("record_fields_write_failed", 503) from exc
        finish_stage_authority_for_change(completed)
        return completed, changed

    # The job status each stored stage state can project to. A row whose state and
    # projection disagree (a staged state with no staged commit, a failed state that
    # carries one) is a corrupt stage row: recovery answers it as a failure, never as
    # a found job. A state with no entry here has no product writer for a stage row
    # and is refused the same way.
    _RECOVERY_JOB_STATUSES = {
        ChangeState.STAGING: frozenset({"running", "queued"}),
        ChangeState.FAILED: frozenset({"failed"}),
        ChangeState.STAGED: frozenset({"staged"}),
        ChangeState.AWAITING_APPROVAL: frozenset({"staged"}),
        ChangeState.APPROVED: frozenset({"staged"}),
        ChangeState.PUBLISHING: frozenset({"staged"}),
        ChangeState.PUBLISHED: frozenset({"staged"}),
        ChangeState.SUPERSEDED: frozenset({"staged"}),
        ChangeState.ROLLED_BACK: frozenset({"staged"}),
    }

    def recover_stage(
        self, *, tenant: Any, idempotency_key: str | None = None,
        change_set_id: str | None = None,
    ) -> dict[str, Any]:
        """Read an author's reserved stage request without current turn authority."""
        if (bool(idempotency_key) == bool(change_set_id)
                or (idempotency_key is not None and (
                    not isinstance(idempotency_key, str) or not idempotency_key.strip()
                    or len(idempotency_key) > 200))
                or (change_set_id is not None and (
                    not isinstance(change_set_id, str) or not re.fullmatch(
                        r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", change_set_id)))):
            raise CustomizationServiceError("invalid_recovery_request", 422)
        tenant_id = _tenant_id(tenant)
        if not enabled(5, tenant_id):
            raise CustomizationServiceError("customization_stage_disabled", 404)
        binding = _binding(tenant)
        if binding.role not in {"owner", "editor"}:
            raise CustomizationServiceError("tenant_role_denied", 403)
        tier = entitlements.resolve_tier(tenant)
        roles, elevated = entitlements.resolve_roles(tenant)
        if not entitlements.entitlements_for(tier, roles, elevated).get("build", False):
            raise CustomizationServiceError("builder_entitlement_missing", 403)
        not_found = {
            "contract": "leaf.customization-stage-recovery.v1", "status": "not_found",
        }
        try:
            if change_set_id is not None:
                change = self.store.get_change_set(
                    tenant_id=tenant_id, change_set_id=change_set_id
                )
            else:
                idempotency_key = self._author_stage_key(
                    tenant_id, idempotency_key, binding.subject
                )
                change = self.store.get_change_set_by_idempotency(
                    tenant_id=tenant_id, idempotency_key=idempotency_key
                )
                for _ in range(_FAILED_RETRY_MAX_HOPS):
                    if change.state is not ChangeState.FAILED:
                        break
                    successor_key = _after_failed_key(idempotency_key, change.change_set_id)
                    try:
                        successor = self.store.get_change_set_by_idempotency(
                            tenant_id=tenant_id, idempotency_key=successor_key
                        )
                    except ChangeSetNotFoundError:
                        break
                    if successor.author_subject != binding.subject:
                        break
                    change, idempotency_key = successor, successor_key
        except ChangeSetNotFoundError:
            return not_found
        except CustomizationServiceError as exc:
            if exc.code == "record_fields_read_failed":
                raise CustomizationServiceError("customization_stage_failed", 503) from exc.__cause__
            raise
        except ToolRecordFieldError as exc:
            raise CustomizationServiceError("record_fields_invalid", 503) from exc
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("customization_stage_failed", 503) from exc
        if change.author_subject != binding.subject:
            return not_found
        if change.request_description is None and change.request_fingerprint is None:
            return not_found
        if (
            isinstance(change.idempotency_key, str)
            and change.idempotency_key.startswith("ui-save:")
            and isinstance(change.request_description, str)
            and change.request_description.startswith("ui-save:")
        ):
            return not_found
        if not _stage_request_matches(change):
            raise CustomizationServiceError("customization_stage_failed", 503)
        if change.state is ChangeState.CREATED:
            return {
                "contract": "leaf.customization-stage-recovery.v1",
                "status": "admission_pending", "retry_after_ms": 1000,
            }
        try:
            job = self.stage_status_change(change)
        except CustomizationServiceError:
            raise
        except Exception as exc:
            raise CustomizationServiceError("customization_stage_failed", 503) from exc
        if job.get("status") not in self._RECOVERY_JOB_STATUSES.get(change.state, frozenset()):
            raise CustomizationServiceError("customization_stage_failed", 503)
        if change_set_id is not None:
            job = {**job, "version": change.version}
        return {
            "contract": "leaf.customization-stage-recovery.v1",
            "status": "found", "job": job,
        }

    def retry_author_stage(
        self, *, tenant: Any, change_set_id: str, expected_version: int,
        expected_attempt: int, authority_session_id: str | None,
        authority_turn_id: str | None,
    ) -> dict[str, Any]:
        # Lookup checks rollout, role, entitlement, original author and stored
        # request fingerprint before any admission charge or mutation.
        recovered = self.recover_stage(tenant=tenant, change_set_id=change_set_id)
        if recovered["status"] != "found":
            return recovered
        if (type(expected_version) is not int or expected_version < 0
                or type(expected_attempt) is not int or expected_attempt < 0):
            raise CustomizationServiceError("invalid_recovery_request", 422)
        if not all(isinstance(value, str) and re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", value)
                for value in (authority_session_id, authority_turn_id)):
            raise CustomizationServiceError("stage_authority_invalid", 409)
        if deps.stage_author_identity(tenant, authority_session_id, authority_turn_id) is None:
            raise CustomizationServiceError("stage_authority_invalid", 409)
        binding = _binding(tenant)
        tenant_id = _tenant_id(tenant)
        keep_authority = False
        try:
            failed = self.store.get_change_set(tenant_id=tenant_id, change_set_id=change_set_id)

            def admit_retry() -> None:
                # The store calls this only for a new retry, before replacing the
                # failed attempt's authority tuple. Replays skip admission.
                if (failed.version, failed.stage_attempt) != (expected_version, expected_attempt):
                    raise ChangeSetConflictError("request changed before retry admission")
                if agent_gate.recorded_author_plan_mode(
                    failed.tenant_id, failed.authority_session_id, failed.authority_turn_id,
                ):
                    # Plan retries are new, separately approved enqueue requests.
                    raise CustomizationServiceError("plan_required", 409)
                author_quota.enforce(
                    tenant_id, entitlements.resolve_tier(tenant),
                    idempotency_key=f"stage-retry:{change_set_id}:{expected_version}:{expected_attempt}",
                    authority_session_id=(authority_session_id
                                          if authority_session_id == failed.authority_session_id else None),
                    tool_target=failed.tool_target,
                )

            self._authority().authorize_stage(
                binding=binding,
                builder_entitlement=BuilderEntitlement(tenant_id, binding.subject, True, True),
            )
            if _harness_misconfigured():
                raise CustomizationServiceError("customization_harness_unavailable", 503)
            change = self.store.retry_stage(
                tenant_id=tenant_id, change_set_id=change_set_id,
                author_subject=binding.subject, expected_version=expected_version,
                expected_attempt=expected_attempt, authority_session_id=authority_session_id,
                authority_turn_id=authority_turn_id,
                admit=admit_retry,
            )
            keep_authority = (change.authority_session_id, change.authority_turn_id) == (
                authority_session_id, authority_turn_id)
            return {"contract": "leaf.customization-stage-recovery.v1", "status": "found",
                    "job": {**self.stage_status_change(change), "version": change.version}}
        except ChangeSetNotFoundError:
            return {"contract": "leaf.customization-stage-recovery.v1", "status": "not_found"}
        except ChangeSetConflictError as exc:
            raise CustomizationServiceError("stage_retry_conflict", 409) from exc
        finally:
            if not keep_authority:
                # A concurrent retry can join another turn's winning job. Only
                # this unused, verified dedicated turn may then be released.
                try:
                    import turn_runner
                    turn_runner.finish_stage_authority(
                        tenant_id, authority_session_id, authority_turn_id,
                        binding.subject, stop_reason="stage_retry_not_admitted",
                    )
                except Exception as exc:
                    _LOG.warning("stage_retry_authority_cleanup_failed: exception=%s", type(exc).__name__)

    def stage_status(self, *, tenant: Any, change_set_id: str) -> dict[str, Any]:
        try:
            change = self.store.get_change_set(
                tenant_id=_tenant_id(tenant), change_set_id=change_set_id
            )
        except ToolRecordFieldError as exc:
            raise CustomizationServiceError("record_fields_invalid", 503) from exc
        result = self.stage_status_change(change, viewer_subject=getattr(tenant, "subject", None))
        if (result["status"] == "staged" and change.state is ChangeState.STAGED
                and change.change_kind in {"create", "revise"}):
            # Advisory UI hint only; the delete route re-checks role, tenant and state.
            try:
                binding = _binding(tenant)
            except CustomizationServiceError:
                binding = None
            if binding is not None and getattr(binding, "role", None) in {"owner", "editor"}:
                result["deletable"] = True
        import customization_stage_grants

        if (customization_stage_grants.ttl_s() is not None
                and result["status"] == "queued"
                and change.tool_target in _CAD_PACKAGE_ROOTS
                and getattr(tenant, "subject", None) == change.author_subject):
            try:
                grant = self.store.get_stage_grant(change.tenant_id, change.change_set_id)
                if grant is not None and grant["revoked_ms"] is None:
                    result["withdrawable"] = True
            except Exception:
                pass
        return result

    def stage_source(
        self, *, tenant: Any, change_set_id: str, admit_review_call: Callable[[str], bool],
        package: bool = False,
    ) -> tuple[bytes, dict[str, str]]:
        """Read an active stage artifact for its author or an eligible reviewer."""
        def eligible(*, charge_review: bool = False) -> tuple[ChangeSet, str | None]:
            tenant_id = _tenant_id(tenant)
            if not enabled(5, tenant_id):
                raise CustomizationServiceError("customization_stage_disabled", 404)
            binding = _binding(tenant)
            if (not binding or binding.verified is not True or binding.tenant_id != tenant_id
                    or not isinstance(binding.subject, str) or not binding.subject.strip()
                    or binding.subject != getattr(tenant, "subject", None)):
                raise CustomizationServiceError("tenant_identity_binding_unavailable", 403)
            if binding.role not in {"owner", "editor", "reviewer"}:
                raise CustomizationServiceError("tenant_role_denied", 403)
            key = {"tenant_id": tenant_id, "change_set_id": change_set_id}
            is_author = False
            try:
                change = self.store.get_change_set(**key)
                import trial_actor
                same_org_template = (
                    self._template_stage_package(change) is not None
                    and not trial_actor.is_trial_context(tenant)
                )
                is_author = binding.role in {"owner", "editor"} and (
                    change.author_subject == binding.subject or same_org_template
                )
            finally:
                # A failed lookup still costs a token on the initial check.
                if charge_review and not is_author and not admit_review_call(binding.subject):
                    raise CustomizationServiceError("review_rate_limited", 429)
            # Package export: the author may download any target, staged or published
            # (published rows keep staged_commit/catalog_digest); reviewers stay archicad + STAGED.
            author_package = package and is_author
            if (change.tenant_id != tenant_id or change.change_set_id != change_set_id
                    or not change.author_subject
                    or not (change.state is ChangeState.STAGED
                            or (author_package and change.state is ChangeState.PUBLISHED))
                    or (package and change.tool_target not in ("archicad", "revit")
                        and not (author_package and change.tool_target in {"branch", "studio", None}))
                    or change.change_kind not in {"create", "revise"}
                    or not isinstance(change.staged_commit, str)
                    or not re.fullmatch(r"[a-f0-9]{40}", change.staged_commit)
                    or not isinstance(change.catalog_digest, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", change.catalog_digest)):
                raise CustomizationServiceError("stage_source_not_available", 404)
            if is_author:
                tier = entitlements.resolve_tier(tenant)
                roles, elevated = entitlements.resolve_roles(tenant)
                if not entitlements.entitlements_for(tier, roles, elevated).get("build", False):
                    raise CustomizationServiceError("builder_entitlement_missing", 403)
                return change, None
            if binding.role == "editor" or not customization_flags.inline_review_enabled(tenant_id):
                raise CustomizationServiceError("stage_source_not_available", 404)
            review = self.store.get_review_decision(**key, staged_commit=change.staged_commit)
            request = self.store.get_publication_request(**key)
            self._review_eligibility(
                binding, change, review, request, gate_open=enabled(6, tenant_id),
                staged_commit=change.staged_commit, catalog_digest=change.catalog_digest,
            )
            return change, binding.subject

        def declaration(change: ChangeSet) -> tuple[str, str]:
            if change.tool_target in _CAD_PACKAGE_ROOTS:
                fields = self._branch_receipt_fields(change)
                root = fields["package_path"]
                entry = f"{root}/main.csx"
                if entry not in fields["package_files"]:
                    raise CustomizationServiceError("stage_source_not_available", 404)
                return root.split("/", 1)[1], entry
            tool = self._staged_tool(change)
            slug = tool.get("name")
            is_script = tool.get("kind") == "script"
            if (not isinstance(slug, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", slug)
                    or not is_script or tool.get("entry") != f"tools/{slug}/tool.py"):
                raise CustomizationServiceError("stage_source_not_available", 404)
            return slug, tool["entry"]

        change, reviewer_subject = eligible(charge_review=True)
        if reviewer_subject is not None or change.tool_target in ("archicad", "revit"):
            # CAD packages can share the same registry digest across commits.
            # Compare both values with the durable staging transition before reading.
            staged = {
                (event.staged_commit, event.catalog_digest)
                for event in self.store.audit_events(
                    tenant_id=change.tenant_id, change_set_id=change.change_set_id,
                )
                if event.tenant_id == change.tenant_id and event.change_set_id == change.change_set_id
                and event.prior_state is ChangeState.STAGING and event.next_state is ChangeState.STAGED
            }
            if staged != {(change.staged_commit, change.catalog_digest)}:
                raise CustomizationServiceError("stage_source_not_available", 404)
            if self._template_stage_package(change) is None:
                self._verify_catalog(change.tenant_id, change.staged_commit, change.catalog_digest)
        slug, path = declaration(change)
        # Metadata reads can block too. Recheck before crossing the private hop.
        if eligible() != (change, reviewer_subject):
            raise CustomizationServiceError("stage_source_not_available", 404)
        if package:
            if self._template_stage_package(change) is not None:
                files, name = self._branch_package_files(change)
                if name != slug:
                    raise CustomizationServiceError("stage_source_not_available", 404)
            elif change.tool_target in ("archicad", "revit"):
                _, files = self._verify_branch_stage_policy(change, self._raw_receipt(change))
            elif change.tool_target == "branch":
                files, name = self._branch_package_files(change)
                if name != slug:
                    raise CustomizationServiceError("stage_source_not_available", 404)
            else:
                source, _ = self._harness_staged_source(change, slug)
                files = {
                    "tool.json": json.dumps(self._staged_tool(change), indent=2, sort_keys=True).encode("utf-8"),
                    "tool.py": source,
                }
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output:
                for name, contents in files.items():
                    output.writestr(f"{slug}/{name}", contents)
            data = archive.getvalue()
            headers = {
                "Content-Disposition": f'attachment; filename="{slug}.zip"',
                "X-Leaf-Source-Commit": change.staged_commit,
                "X-Leaf-Package-Target": change.tool_target or "studio",
            }
        elif change.tool_target in _CAD_PACKAGE_ROOTS:
            data, headers = self._branch_staged_source(change, path)
        else:
            data, headers = self._harness_staged_source(change, slug)
        if eligible() != (change, reviewer_subject) or declaration(change) != (slug, path):
            raise CustomizationServiceError("stage_source_not_available", 404)
        if eligible() != (change, reviewer_subject):
            raise CustomizationServiceError("stage_source_not_available", 404)
        return data, headers if package else {**headers, "X-Leaf-Source-Path": path}

    def host_test_run(
        self, *, tenant: Any, change_set_id: str, args: Mapping[str, Any], units_per_m: float,
        admit_review_call: Callable[[str], bool], drawing_seed: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run a staged CAD package in the harness host emulator (leaf.host-run/v1 section 3).

        Archicad, Branch (AutoCAD) and Revit packages run; Studio packages do not. Eligibility
        is exactly ``stage_source(package=True)``: the same package bytes the download serves
        are the ones run. ``drawing_seed`` (optional, <= 448 KiB of JSON) pre-populates the
        emulated drawing. Fails closed: oversize input, a harness that is not configured, or
        any malformed harness output raises; nothing is passed through unchecked.
        """
        if (not isinstance(args, Mapping) or type(units_per_m) not in (int, float)
                or not math.isfinite(units_per_m) or not 0 < units_per_m <= HOST_RUN_MAX_UNITS_PER_M
                or (drawing_seed is not None and not isinstance(drawing_seed, Mapping))):
            raise CustomizationServiceError("invalid_host_run_request", 422)
        try:
            encoded_args = json.dumps(dict(args), allow_nan=False, separators=(",", ":"))
            encoded_seed = (None if drawing_seed is None
                            else json.dumps(dict(drawing_seed), allow_nan=False, separators=(",", ":")))
        except (TypeError, ValueError, RecursionError) as exc:
            raise CustomizationServiceError("invalid_host_run_request", 422) from exc
        if len(encoded_args.encode("utf-8")) > HOST_RUN_MAX_ARGS_BYTES:
            raise CustomizationServiceError("host_run_request_too_large", 413)
        if encoded_seed is not None and len(encoded_seed.encode("utf-8")) > HOST_RUN_MAX_SEED_BYTES:
            raise CustomizationServiceError("host_run_request_too_large", 413)
        # Eligibility comes from the staged change's own tool_target, before any package read.
        staged_target = _host_run_staged_target(self, tenant, change_set_id)
        data, headers = self.stage_source(
            tenant=tenant, change_set_id=change_set_id, admit_review_call=admit_review_call, package=True,
        )
        # Authors can export Studio packages too; only CAD host packages run here.
        target = _host_run_package_target(staged_target, headers)
        slug, files = _host_run_package_files(data, headers)
        if _harness_misconfigured():
            raise CustomizationServiceError("host_emulator_unavailable", 503)
        url, secret = _harness_config()
        started = time.monotonic()
        payload: dict[str, Any] = {"target": target, "files": files, "args": json.loads(encoded_args)}
        if encoded_seed is not None:
            payload["drawing_seed"] = json.loads(encoded_seed)
        body = _host_run_post(url, secret, _tenant_id(tenant), payload)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        envelope = _host_run_envelope(body, slug, float(units_per_m), elapsed_ms, host=target)
        if target == "branch":
            envelope["package_digest"] = _branch_preview_digest(files)
        return envelope

    def stage_manifest(
        self, *, tenant: Any, change_set_id: str, admit_review_call: Callable[[str], bool],
    ) -> dict[str, Any]:
        """The parsed tool.json of a staged package (Studio Test tool palette).

        Same eligibility as ``stage_source(package=True)``: no new read surface, only the
        manifest out of the package the author can already download.
        """
        staged_target = _host_run_staged_target(self, tenant, change_set_id)
        data, headers = self.stage_source(
            tenant=tenant, change_set_id=change_set_id, admit_review_call=admit_review_call, package=True,
        )
        target = _host_run_package_target(staged_target, headers)
        slug, files = _host_run_package_files(data, headers, require_entry=False)
        try:
            manifest = json.loads(files["tool.json"], parse_constant=_refuse_json_constant)
        except (ValueError, RecursionError) as exc:
            raise CustomizationServiceError("stage_source_not_available", 404) from exc
        if not isinstance(manifest, dict):
            raise CustomizationServiceError("stage_source_not_available", 404)
        return {
            "change_set_id": change_set_id, "name": slug,
            "target": target,
            "source_commit": headers.get("X-Leaf-Source-Commit"),
            **({"package_digest": _branch_preview_digest(files)} if target == "branch" else {}),
            **(_staged_library(tenant, headers.get("X-Leaf-Source-Commit"), files, manifest.get("capabilities"))
               if target == "archicad" else {}),
            "manifest": manifest,
        }

    _UI_SAVE_REPLAY_STATES = frozenset({
        ChangeState.STAGED,
        ChangeState.AWAITING_APPROVAL,
        ChangeState.APPROVED,
        ChangeState.PUBLISHING,
        ChangeState.PUBLISHED,
    })

    def _ui_save_response(
        self,
        *,
        child: ChangeSet,
        parent: ChangeSet,
        tool_name: str,
        target: str,
        package_path: str,
        manifest: Mapping[str, Any],
        package_digest: str,
    ) -> dict[str, Any]:
        return {
            "contract": "leaf.customization-ui-save.v1",
            "status": child.state.value,
            "change_set_id": child.change_set_id,
            "parent_change_set_id": parent.change_set_id,
            "parent_commit": parent.staged_commit,
            "target": target,
            "name": tool_name,
            "tool_name": tool_name,
            "version": manifest["version"],
            "staged_commit": child.staged_commit,
            "source_commit": child.staged_commit,
            "catalog_digest": child.catalog_digest,
            "package_digest": package_digest,
            "package_path": package_path,
            "poll_url": f"/api/author/stages/{child.change_set_id}",
            "manifest": dict(manifest),
            "receipt": self._raw_receipt(child),
            "model_invoked": False,
        }

    def authorize_ui_save_actor(
        self,
        *,
        tenant: Any,
        admit_review_call: Callable[[str], bool],
    ) -> tuple[str, TenantBinding]:
        """Verify tenant binding, builder role, entitlement, stage authority, and rate limit."""
        tenant_id = _tenant_id(tenant)
        if not enabled(5, tenant_id):
            raise CustomizationServiceError("customization_stage_disabled", 404)
        binding = _binding(tenant)
        if (
            not binding
            or binding.verified is not True
            or binding.tenant_id != tenant_id
            or not isinstance(binding.subject, str)
            or not binding.subject.strip()
            or binding.subject != getattr(tenant, "subject", None)
        ):
            raise CustomizationServiceError("tenant_identity_binding_unavailable", 403)
        if binding.role not in {"owner", "editor"}:
            raise CustomizationServiceError("tenant_role_denied", 403)
        tier = entitlements.resolve_tier(tenant)
        roles, elevated = entitlements.resolve_roles(tenant)
        if not entitlements.entitlements_for(tier, roles, elevated).get("build", False):
            raise CustomizationServiceError("builder_entitlement_missing", 403)
        self._authority().authorize_stage(
            binding=binding,
            builder_entitlement=BuilderEntitlement(tenant_id, binding.subject, True, True),
        )
        if not admit_review_call(binding.subject):
            raise CustomizationServiceError("review_rate_limited", 429)
        return tenant_id, binding

    def ui_save_stage_raw(
        self,
        *,
        tenant: Any,
        parent_change_set_id: str,
        raw_body: bytes,
        header_idempotency_key: str | None = None,
        authorized_actor: tuple[str, TenantBinding] | None = None,
        admit_review_call: Callable[[str], bool],
    ) -> tuple[dict[str, Any], bool]:
        """Parse the raw JSON body off the event loop (L6) and run ``ui_save_stage``."""
        if authorized_actor is None:
            authorized_actor = self.authorize_ui_save_actor(
                tenant=tenant, admit_review_call=admit_review_call,
            )
        try:
            parsed = ui_save_validate.parse_ui_save_request(raw_body)
        except ui_save_validate.UiSaveValidationError as exc:
            raise CustomizationServiceError("invalid_ui_save_request", 422, failures=exc.failures) from exc
        body_idem = parsed["idempotency_key"]
        if header_idempotency_key is not None and body_idem is not None and header_idempotency_key != body_idem:
            raise CustomizationServiceError(
                "invalid_ui_save_request", 422,
                failures=[{"rule": "invalid_field", "path": "idempotency_key",
                           "message": "Idempotency-Key header and body idempotency_key must match"}],
            )
        effective_idem = body_idem if body_idem is not None else header_idempotency_key
        return self.ui_save_stage(
            tenant=tenant,
            parent_change_set_id=parent_change_set_id,
            tool_json=parsed["tool_json"],
            expected_parent_commit=parsed["expected_parent_commit"],
            expected_parent_version=parsed["expected_parent_version"],
            idempotency_key=effective_idem,
            admit_review_call=admit_review_call,
            authorized_actor=authorized_actor,
        )

    def ui_save_stage(
        self,
        *,
        tenant: Any,
        parent_change_set_id: str,
        tool_json: Mapping[str, Any],
        expected_parent_commit: str,
        expected_parent_version: str | None = None,
        idempotency_key: str | None = None,
        admit_review_call: Callable[[str], bool],
        authorized_actor: tuple[str, TenantBinding] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Create a new staged CAD tool version from presentation-only tool.json edits.

        Never calls any LLM/harness and never bypasses review or online signing:
        the resulting stage starts ``STAGED`` with ``review.status = "unreviewed"``
        and passes through the exact canonical review -> publish -> sign pipeline.
        """
        if authorized_actor is None:
            tenant_id, binding = self.authorize_ui_save_actor(
                tenant=tenant, admit_review_call=admit_review_call,
            )
        else:
            tenant_id, binding = authorized_actor
            if (
                tenant_id != _tenant_id(tenant)
                or binding.tenant_id != tenant_id
                or binding.verified is not True
                or binding.subject != getattr(tenant, "subject", None)
            ):
                raise CustomizationServiceError("tenant_identity_binding_unavailable", 403)

        # Strict tenant + actor lookup: missing or cross-tenant parent is always 404.
        try:
            parent = self.store.get_change_set(tenant_id=tenant_id, change_set_id=parent_change_set_id)
        except ChangeSetNotFoundError as exc:
            raise CustomizationServiceError("stage_not_available", 404) from exc
        template_pkg = self._template_stage_package(parent)
        import trial_actor
        same_org_template = template_pkg is not None and not trial_actor.is_trial_context(tenant)
        if (
            parent.tenant_id != tenant_id
            or parent.change_set_id != parent_change_set_id
            or not parent.author_subject
            or not (parent.author_subject == binding.subject or same_org_template)
            or self._change_deleted(parent)
        ):
            raise CustomizationServiceError("stage_not_available", 404)
        if parent.state in {ChangeState.SUPERSEDED, ChangeState.ROLLED_BACK, ChangeState.CONFLICTED}:
            raise CustomizationServiceError("stale_parent", 409)
        if (
            parent.state not in {ChangeState.STAGED, ChangeState.PUBLISHED}
            or not isinstance(parent.staged_commit, str)
            or not _UI_SAVE_SHA40_RE.fullmatch(parent.staged_commit)
            or not isinstance(parent.catalog_digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", parent.catalog_digest)
        ):
            raise CustomizationServiceError("stage_not_available", 404)
        if parent.tool_target not in _CAD_PACKAGE_ROOTS:
            raise CustomizationServiceError("ui_save_target_unsupported", 422)

        target = parent.tool_target
        root_dir = _CAD_PACKAGE_ROOTS[target]
        if expected_parent_commit != parent.staged_commit:
            raise CustomizationServiceError("stale_parent", 409)

        # Read authoritative parent files directly from server storage (Git or immutable template).
        parent_code_blobs: dict[str, tuple[str, str]] = {}
        if template_pkg is not None:
            tool_name, raw_files = template_pkg
            parent_files = dict(raw_files)
            package_path = f"{root_dir}/{tool_name}"
        else:
            self._verify_catalog(tenant_id, parent.staged_commit, parent.catalog_digest)
            receipt = self._branch_receipt_fields(parent)
            package_path = receipt["package_path"]
            tool_name = package_path.split("/", 1)[1]
            parent_bare = _bare_repo(tenant_id)
            parent_files = {}
            for entry in _git(
                parent_bare, "ls-tree", "-r", "-z", parent.staged_commit, "--", package_path + "/",
            ).split("\0"):
                if not entry:
                    continue
                meta, _, full_path = entry.partition("\t")
                mode, kind, oid = meta.split(" ")
                if mode not in {"100644", "100755"} or kind != "blob":
                    raise CustomizationServiceError("stage_source_not_available", 404)
                rel = full_path[len(package_path) + 1:]
                parent_files[rel] = _git_blob(parent_bare, oid)
                if rel != "tool.json":
                    parent_code_blobs[rel] = (mode, oid)
            if sorted(f"{package_path}/{rel}" for rel in parent_files) != receipt["package_files"]:
                raise CustomizationServiceError("stage_source_not_available", 404)

        if "tool.json" not in parent_files or "main.csx" not in parent_files:
            raise CustomizationServiceError("stage_source_not_available", 404)

        try:
            parent_manifest = ui_save_validate.strict_parse_json_object(
                parent_files["tool.json"], root_path="parent.tool.json",
            )
        except ui_save_validate.UiSaveValidationError as exc:
            raise CustomizationServiceError("stage_source_not_available", 404) from exc
        if parent_manifest.get("name") != tool_name:
            raise CustomizationServiceError("stage_source_not_available", 404)
        parent_semver = ui_save_validate.parse_semver(parent_manifest.get("version"))
        if parent_semver is None:
            raise CustomizationServiceError("stage_source_not_available", 404)
        if expected_parent_version is not None and expected_parent_version != parent_manifest["version"]:
            raise CustomizationServiceError("stale_parent", 409)

        # Presentation-only diff validation (reconstructs manifest from server parent).
        try:
            merged_manifest = ui_save_validate.validate_presentation_diff(
                parent_manifest, tool_json, target=target,
            )
        except ui_save_validate.UiSaveValidationError as exc:
            raise CustomizationServiceError("ui_save_invalid", 422, failures=exc.failures) from exc

        # Deterministic request fingerprint (timestamp-free) and early idempotency replay
        # lookup BEFORE published-lineage stale checks or main-branch base lookup (L2).
        try:
            request_fingerprint = hashlib.sha256(
                online_signer.canonical_json({
                    "parent_commit": expected_parent_commit,
                    "params": merged_manifest["params"],
                })
            ).hexdigest()
        except ValueError as exc:
            raise CustomizationServiceError(
                "ui_save_invalid", 422,
                failures=[{"rule": "V15", "path": "params", "message": "manifest must use whole-numbered JSON (V15)"}],
            ) from exc

        if idempotency_key is not None:
            scoped_key = "ui-save:" + hashlib.sha256(
                json.dumps(
                    [tenant_id, binding.subject, parent.change_set_id, idempotency_key],
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            try:
                existing = self.store.get_change_set_by_idempotency(
                    tenant_id=tenant_id, idempotency_key=scoped_key,
                )
            except ChangeSetNotFoundError:
                existing = None
            if existing is not None:
                expected_marker = f"ui-save:{parent.change_set_id}:{expected_parent_commit}"
                same_request = (
                    existing.author_subject == binding.subject
                    and existing.tool_target == target
                    and existing.request_description == expected_marker
                    and existing.request_fingerprint == request_fingerprint
                    and existing.state in self._UI_SAVE_REPLAY_STATES
                )
                if not same_request:
                    raise CustomizationServiceError("idempotency_replay", 409)
                replay_files, _ = self._branch_package_files(existing)
                replay_checked = check_branch_package(replay_files, tool_name, target=target)
                if not replay_checked.ok or replay_checked.manifest is None or replay_checked.package_digest is None:
                    raise CustomizationServiceError("stage_source_not_available", 404)
                return self._ui_save_response(
                    child=existing,
                    parent=parent,
                    tool_name=tool_name,
                    target=target,
                    package_path=package_path,
                    manifest=replay_checked.manifest,
                    package_digest=replay_checked.package_digest,
                ), False
        else:
            scoped_key = f"ui-save:{uuid4().hex}"

        # Resolve target bare repo & base commit before stamping and checking published lineage.
        if template_pkg is not None:
            bare = _ensure_bare_repo(tenant_id)
            base_commit = _git(bare, "rev-parse", "--verify", "refs/heads/main")
            release = self._release()
            release_id = release.release_id
            contract_digest = release.workspace_contract_sha256
        else:
            bare = _bare_repo(tenant_id)
            base_commit = parent.base_commit
            release_id = parent.desired_platform_release
            contract_digest = parent.workspace_contract_digest
        catalog_digest = hashlib.sha256(_git_blob(bare, f"{base_commit}:registry.json")).hexdigest()

        # Check published lineage for stale parent & determine create vs revise seed.
        latest_pub_row: ChangeSet | None = None
        latest_pub_semver: tuple[int, int, int] | None = None
        try:
            published_rows = self.store.list_published_branch_change_sets(
                tenant_id=tenant_id, tool_name=tool_name, target=target,
            )
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc
        candidate_pubs = [
            row for row in published_rows
            if row.tenant_id == tenant_id
            and isinstance(row.staged_commit, str)
            and _UI_SAVE_SHA40_RE.fullmatch(row.staged_commit)
        ]
        pub_kinds = _git_object_types(bare, [f"{row.staged_commit}:{package_path}" for row in candidate_pubs])
        for row, kind in zip(candidate_pubs, pub_kinds):
            if kind != "tree":
                continue
            try:
                if self._branch_receipt_fields(row)["package_path"] != package_path:
                    continue
                pub_manifest = json.loads(_git_blob(bare, f"{row.staged_commit}:{package_path}/tool.json"))
            except (CustomizationServiceError, ValueError, RecursionError):
                continue
            pub_ver = ui_save_validate.parse_semver(
                pub_manifest.get("version") if isinstance(pub_manifest, Mapping) else None
            )
            if pub_ver is None:
                continue
            if row.change_set_id != parent.change_set_id:
                if parent.state is ChangeState.PUBLISHED and pub_ver > parent_semver:
                    raise CustomizationServiceError("stale_parent", 409)
                if parent.state is ChangeState.STAGED and pub_ver >= parent_semver:
                    raise CustomizationServiceError("stale_parent", 409)
            if latest_pub_semver is None or pub_ver > latest_pub_semver:
                latest_pub_semver = pub_ver
                latest_pub_row = row

        if customization_flags.plugin_builder_enabled(tenant_id):
            tools_dir = os.environ.get("LEAF_TENANT_TOOLS_DIR", "").strip()
            if tools_dir:
                try:
                    cat_info = tenant_catalog.list_tool_versions(
                        tools_dir, tenant_id, tool_name, target=target,
                    )
                except (tenant_catalog.TenantCatalogError, OSError):
                    cat_info = None
                if isinstance(cat_info, Mapping):
                    versions_list = cat_info.get("versions") or []
                    for item in versions_list:
                        v = ui_save_validate.parse_semver(item.get("version") if isinstance(item, Mapping) else None)
                        if v is None:
                            continue
                        if parent.state is ChangeState.PUBLISHED and v > parent_semver:
                            raise CustomizationServiceError("stale_parent", 409)
                        if parent.state is ChangeState.STAGED and v >= parent_semver:
                            raise CustomizationServiceError("stale_parent", 409)
                    if target == "revit" and cat_info.get("pinned_version"):
                        newest = next(iter(versions_list), None)
                        if not newest or cat_info["pinned_version"] != newest.get("version"):
                            raise CustomizationServiceError("stale_parent", 409)

        base_has_manifest = (
            _git_object_types(bare, [f"{base_commit}:{package_path}/tool.json"])[0] == "blob"
        )
        seed_pkg_tree_oid: str | None = None
        if target == "archicad":
            change_kind = "create"
            target_tool_name = None
        elif base_has_manifest:
            if target == "revit":
                raise CustomizationServiceError("branch_tool_exists", 409)
            change_kind = "revise"
            target_tool_name = tool_name
        elif latest_pub_row is not None and latest_pub_row.staged_commit:
            change_kind = "revise"
            target_tool_name = tool_name
            seed_pkg_tree_oid = _git(bare, "rev-parse", f"{latest_pub_row.staged_commit}:{package_path}")
        else:
            change_kind = "create"
            target_tool_name = None

        # Server stamps next patch version, provenance.modified, and unreviewed status.
        next_version = ui_save_validate.bump_patch_version(parent_manifest["version"])
        merged_manifest["version"] = next_version
        provenance = dict(merged_manifest["provenance"])
        provenance["modified"] = datetime.now(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
        merged_manifest["provenance"] = provenance
        merged_manifest["review"] = {"status": "unreviewed"}
        try:
            online_signer.canonical_json(merged_manifest)
        except ValueError as exc:
            raise CustomizationServiceError(
                "ui_save_invalid", 422,
                failures=[{"rule": "V15", "path": "tool.json", "message": "manifest is not canonical whole-numbered JSON"}],
            ) from exc

        new_tool_json_bytes = (
            json.dumps(merged_manifest, indent=2, sort_keys=False, ensure_ascii=False, allow_nan=False) + "\n"
        ).encode("utf-8")
        new_files = {**parent_files, "tool.json": new_tool_json_bytes}
        checked = check_branch_package(new_files, tool_name, target=target)
        if not checked.ok or checked.package_digest is None:
            raise CustomizationServiceError("branch_package_invalid", 422, failures=checked.failures)

        # Build the Git commit using pure plumbing, reusing parent code blobs verbatim.
        new_change_set_id = str(uuid4())
        pkg_tree_oid = _build_ui_save_package_tree(
            bare,
            parent_code_blobs=parent_code_blobs,
            parent_files=parent_files,
            new_tool_json_bytes=new_tool_json_bytes,
        )
        new_commit_tree = _git_splice_package_tree(
            bare, base_commit=base_commit, root_dir=root_dir, tool_name=tool_name, pkg_tree_oid=pkg_tree_oid,
        )
        if seed_pkg_tree_oid is not None:
            seed_tree = _git_splice_package_tree(
                bare, base_commit=base_commit, root_dir=root_dir, tool_name=tool_name, pkg_tree_oid=seed_pkg_tree_oid,
            )
            commit_parent = _git_commit_tree(
                bare,
                tree_oid=seed_tree,
                parent_commit=base_commit,
                message=f"seed published {target} package: {tool_name}",
            )
        else:
            commit_parent = base_commit
        staged_commit = _git_commit_tree(
            bare,
            tree_oid=new_commit_tree,
            parent_commit=commit_parent,
            message=f"ui-save {target} tool: {tool_name} {next_version}",
        )
        change_ref = f"refs/leaf/changes/{new_change_set_id}"
        _git_bytes(bare, "update-ref", change_ref, staged_commit, _UI_SAVE_NULL_SHA)

        # Phase 1: pre-DB verification (ref is guaranteed uncommitted on any error).
        try:
            self._verify_catalog(tenant_id, staged_commit, catalog_digest)
            proposed = ChangeSet(
                change_set_id=new_change_set_id,
                tenant_id=tenant_id,
                idempotency_key=scoped_key,
                state=ChangeState.STAGED,
                version=2,
                base_commit=base_commit,
                staged_commit=staged_commit,
                catalog_digest=catalog_digest,
                desired_platform_release=release_id,
                workspace_contract_digest=contract_digest,
                author_subject=binding.subject,
                approver_subject=None,
                created_at="",
                updated_at="",
                change_kind=change_kind,
                target_tool_name=target_tool_name,
                tool_target=target,
            )
            proposed_receipt = self._raw_receipt(proposed)
            _, verified_files = self._verify_branch_stage_policy(proposed, proposed_receipt)
            if set(verified_files) != set(parent_files) or verified_files.get("tool.json") != new_tool_json_bytes:
                raise CustomizationServiceError("customization_stage_failed", 503)
            for rel, original_bytes in parent_files.items():
                if rel != "tool.json" and verified_files.get(rel) != original_bytes:
                    raise CustomizationServiceError("customization_stage_failed", 503)
        except Exception:
            _git_delete_ref_best_effort(bare, change_ref, staged_commit)
            raise

        # Phase 2: durable DB commit with parent row-version CAS (L3) and post-commit ref guard (L7).
        try:
            stored, created = self.store.record_ui_save_staged(
                tenant_id=tenant_id,
                parent_change_set_id=parent.change_set_id,
                expected_parent_commit=expected_parent_commit,
                expected_parent_row_version=parent.version,
                change_set_id=new_change_set_id,
                idempotency_key=scoped_key,
                base_commit=base_commit,
                staged_commit=staged_commit,
                catalog_digest=catalog_digest,
                desired_platform_release=release_id,
                workspace_contract_digest=contract_digest,
                author_subject=binding.subject,
                change_kind=change_kind,
                target_tool_name=target_tool_name,
                tool_target=target,
                request_fingerprint=request_fingerprint,
            )
        except ChangeSetNotFoundError as exc:
            _git_delete_ref_best_effort(bare, change_ref, staged_commit)
            raise CustomizationServiceError("stage_not_available", 404) from exc
        except ChangeSetConflictError as exc:
            _git_delete_ref_best_effort(bare, change_ref, staged_commit)
            raise CustomizationServiceError("stale_parent", 409) from exc
        except IdempotencyReplayError as exc:
            _git_delete_ref_best_effort(bare, change_ref, staged_commit)
            raise CustomizationServiceError("idempotency_replay", 409) from exc
        except Exception:
            try:
                self.store.get_change_set(tenant_id=tenant_id, change_set_id=new_change_set_id)
            except ChangeSetNotFoundError:
                _git_delete_ref_best_effort(bare, change_ref, staged_commit)
            except Exception:
                # Commit outcome unknown (e.g., transient DB outage after COMMIT); preserve ref.
                pass
            raise

        if not created:
            _git_delete_ref_best_effort(bare, change_ref, staged_commit)
            replay_files, _ = self._branch_package_files(stored)
            replay_checked = check_branch_package(replay_files, tool_name, target=target)
            if not replay_checked.ok or replay_checked.manifest is None or replay_checked.package_digest is None:
                raise CustomizationServiceError("stage_source_not_available", 404)
            return self._ui_save_response(
                child=stored,
                parent=parent,
                tool_name=tool_name,
                target=target,
                package_path=package_path,
                manifest=replay_checked.manifest,
                package_digest=replay_checked.package_digest,
            ), False

        return self._ui_save_response(
            child=stored,
            parent=parent,
            tool_name=tool_name,
            target=target,
            package_path=package_path,
            manifest=merged_manifest,
            package_digest=checked.package_digest,
        ), True

    @staticmethod
    def _template_stage_package(change: ChangeSet) -> tuple[str, dict[str, bytes]] | None:
        """Resolve verified immutable server-template files for a template-seeded stage."""
        release = getattr(change, "desired_platform_release", None)
        if not isinstance(release, str) or not release.startswith("example-template:"):
            return None
        try:
            templates = platform_link.platform_example_templates()
        except Exception:
            return None
        return templates.resolve_template_stage(
            release,
            getattr(change, "staged_commit", None),
            getattr(change, "catalog_digest", None),
            getattr(change, "tool_target", None),
        )

    @staticmethod
    def _branch_staged_source(change: ChangeSet, path: str) -> tuple[bytes, dict[str, str]]:
        """Read the Branch source blob from the staged commit; bounded, digest-bound."""
        template_pkg = CustomizationService._template_stage_package(change)
        if template_pkg is not None:
            name, files = template_pkg
            root = _CAD_PACKAGE_ROOTS.get(change.tool_target)
            prefix = f"{root}/{name}/" if root else ""
            rel = path[len(prefix):] if prefix and path.startswith(prefix) else ""
            data = files.get(rel)
            if data is None:
                raise CustomizationServiceError("stage_source_not_available", 404)
            limit = MAX_PACKAGE_BYTES if change.tool_target in ("archicad", "revit") else MAX_STAGED_SOURCE_BYTES
            if len(data) > limit:
                raise CustomizationServiceError("stage_source_failed", 503)
            blob = hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()
            return data, {"Content-Length": str(len(data)), "X-Leaf-Source-Commit": change.staged_commit or "",
                          "X-Leaf-Source-Blob": blob, "X-Leaf-Source-Sha256": hashlib.sha256(data).hexdigest()}
        try:
            data = _git_blob(_bare_repo(change.tenant_id), f"{change.staged_commit}:{path}")
        except CustomizationServiceError as exc:
            raise CustomizationServiceError("stage_source_failed", 503) from exc
        limit = MAX_PACKAGE_BYTES if change.tool_target in ("archicad", "revit") else MAX_STAGED_SOURCE_BYTES
        if type(data) is not bytes or len(data) > limit:
            raise CustomizationServiceError("stage_source_failed", 503)
        blob = hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()
        return data, {"Content-Length": str(len(data)), "X-Leaf-Source-Commit": change.staged_commit or "",
                      "X-Leaf-Source-Blob": blob, "X-Leaf-Source-Sha256": hashlib.sha256(data).hexdigest()}

    @staticmethod
    def _harness_staged_source(change: ChangeSet, slug: str) -> tuple[bytes, dict[str, str]]:
        """Bound the response before buffering; never follow a credential redirect."""
        if _harness_misconfigured():
            raise CustomizationServiceError("stage_source_failed", 503)
        url, secret = _harness_config()
        response = None
        try:
            import requests
            response = requests.post(
                f"{url}/internal/author/staged-source", timeout=(5, 30),
                headers={"X-Harness-Secret": secret, "X-Tenant-Id": change.tenant_id,
                         "Accept-Encoding": "identity"},
                json={"tenant_id": change.tenant_id, "changeSetId": change.change_set_id,
                      "stagedCommit": change.staged_commit, "slug": slug},
                stream=True, allow_redirects=False,
            )
            if response.status_code != 200:
                raise ValueError("source unavailable")
            length = response.headers.get("Content-Length", "")
            if not re.fullmatch(r"0|[1-9][0-9]{0,5}", length):
                raise ValueError("invalid source length")
            size = int(length)
            commit = response.headers.get("X-Leaf-Source-Commit", "")
            blob = response.headers.get("X-Leaf-Source-Blob", "")
            sha256 = response.headers.get("X-Leaf-Source-Sha256", "")
            if (size > MAX_STAGED_SOURCE_BYTES or commit != change.staged_commit
                    or not re.fullmatch(r"[a-f0-9]{40}", blob)
                    or not re.fullmatch(r"[a-f0-9]{64}", sha256)
                    or response.headers.get("X-Leaf-Tool-Slug") != slug
                    or response.headers.get("Content-Encoding", "identity") != "identity"
                    or response.headers.get("Content-Type") != "application/octet-stream"):
                raise ValueError("invalid source binding")
            chunks: list[bytes] = []
            received = 0
            while received <= size:
                chunk = response.raw.read(min(8192, size + 1 - received), decode_content=False)
                if not chunk:
                    break
                if type(chunk) is not bytes or len(chunk) > min(8192, size + 1 - received):
                    raise ValueError("invalid source chunk")
                received += len(chunk)
                if received > size:
                    raise ValueError("source exceeds declared length")
                chunks.append(chunk)
            data = b"".join(chunks)
            if (received != size or hashlib.sha256(data).hexdigest() != sha256
                    or hashlib.sha1(f"blob {size}\0".encode("ascii") + data).hexdigest() != blob):
                raise ValueError("source digest mismatch")
            return data, {"Content-Length": str(size), "X-Leaf-Source-Commit": commit,
                          "X-Leaf-Source-Blob": blob, "X-Leaf-Source-Sha256": sha256}
        except Exception as exc:
            raise CustomizationServiceError("stage_source_failed", 503) from exc
        finally:
            if response is not None:
                response.close()

    def _change_deleted(self, change: ChangeSet) -> bool:
        if change.state is not ChangeState.REJECTED:
            return False
        probe = getattr(self.store, "change_set_deleted", None)
        return bool(probe and probe(tenant_id=change.tenant_id, change_set_id=change.change_set_id))

    def stage_status_change(self, change: ChangeSet, *, viewer_subject: str | None = None) -> dict[str, Any]:
        if self._change_deleted(change):
            # A deleted built tool reports only its tombstone: no receipt, source or plan.
            return {
                "contract": "leaf.customization-stage-job.v1",
                "change_set_id": change.change_set_id,
                "status": "deleted",
                "change_kind": change.change_kind,
                "attempt": change.stage_attempt,
                "phase": "deleted",
                "updated_at": change.updated_at,
                "poll_url": f"/api/author/stages/{change.change_set_id}",
                "retry_after_ms": 1000,
            }
        if change.staged_commit and change.catalog_digest:
            status = "staged"
        elif change.state is ChangeState.FAILED:
            status = "failed"
        elif (change.state is ChangeState.STAGING and change.stage_lease_owner
              and (change.stage_lease_expires_at or 0) > int(time.time() * 1000)):
            status = "running"
        else:
            status = "queued"
        result: dict[str, Any] = {
            "contract": "leaf.customization-stage-job.v1",
            "change_set_id": change.change_set_id,
            "status": status,
            "change_kind": change.change_kind,
            "attempt": change.stage_attempt,
            "phase": (
                "staged" if status == "staged"
                else "failed" if status == "failed"
                else "authoring" if status == "running"
                else "queued"
            ),
            "updated_at": change.updated_at,
            "poll_url": f"/api/author/stages/{change.change_set_id}",
            "retry_after_ms": 1000,
        }
        if isinstance(change.stage_started_at, str) and change.stage_started_at:
            result["stage_started_at"] = change.stage_started_at
        if (_stage_queue_status_enabled() and status == "queued"
                and change.state is ChangeState.STAGING):
            # FIFO-order hint: retries or fair queuing can start in another order.
            try:
                ahead = self.store.stage_queue_ahead(change)
            except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
                if isinstance(exc, CustomizationServiceError):
                    raise
            else:
                queue = {"ahead": ahead, "position": ahead + 1}
                estimate = _stage_estimate_s()
                if estimate > 0:
                    workers = _stage_worker_count()
                    queue["estimated_wait_s"] = ((ahead + workers - 1) // workers) * estimate
                result["queue"] = queue
        if change.target_tool_name:
            result["target_tool_name"] = change.target_tool_name
        _, create_name = _stage_request_details(change)
        resolved_tool_name = change.target_tool_name or _stage_tool_name(change, create_name)
        if resolved_tool_name:
            result["tool_name"] = resolved_tool_name
        if change.plan_json and change.plan_digest:
            plan = json.loads(change.plan_json)
            result["plan"] = {key: plan[key] for key in ("title", "tool_name", "target", "change_kind")}
            result["plan"]["digest"] = change.plan_digest
        if status in ("staged", "failed") and change.compile_summary_json is not None:
            result["compile"] = {"attempts": json.loads(change.compile_summary_json)}
        if change.tool_target in _CAD_PACKAGE_ROOTS:
            result["target"] = change.tool_target
            if resolved_tool_name and "package_path" not in result:
                result["package_path"] = f"{_CAD_PACKAGE_ROOTS[change.tool_target]}/{resolved_tool_name}"
        if status == "staged":
            key = {"tenant_id": change.tenant_id, "change_set_id": change.change_set_id}
            review = self.store.get_review_decision(**key, staged_commit=change.staged_commit)
            if review is not None:
                result["review"] = {field: review[field] for field in (
                    "decision", "approval_kind", "approver_role", "decided_at",
                )}
            if change.state is ChangeState.PUBLISHED:
                result["publication"] = {"state": "published", "published_at": change.updated_at}
                if change.tool_target in _CAD_PACKAGE_ROOTS:
                    try:
                        published = self._published_branch_result(change)
                        result["publication"].update({
                            field: published[field] for field in ("package_digest", "name", "version")
                        })
                    except Exception:
                        _LOG.warning("publication_digest_unavailable: change_set=%s", change.change_set_id)
            elif change.state in (ChangeState.PUBLISHING, ChangeState.SUPERSEDED, ChangeState.ROLLED_BACK):
                result["publication"] = {"state": change.state.value}
                if change.state is ChangeState.SUPERSEDED:
                    reason = self._superseded_reason(change)
                    if reason is not None:
                        result["publication"]["reason_code"] = reason
            else:
                publication = self.store.get_publication_request(**key)
                if publication is not None:
                    result["publication"] = {"state": publication["status"]}
            receipt = self._raw_receipt(change)
            result["receipt"] = receipt
            model_id = self._stage_model(change)
            if model_id is not None:
                result["model_id"] = model_id
            staged_tool: dict[str, Any] | None = None
            if change.tool_target in _CAD_PACKAGE_ROOTS:
                pkg_path = receipt.get("package_path")
                if isinstance(pkg_path, str) and "/" in pkg_path:
                    pkg_root, pkg_name = pkg_path.split("/", 1)
                    if pkg_root == _CAD_PACKAGE_ROOTS[change.tool_target] and pkg_name:
                        result["tool_name"] = pkg_name
            else:
                try:
                    staged_tool = self._staged_tool(change)
                except (CustomizationServiceError, KeyError, ValueError, OSError) as exc:
                    _LOG.warning(
                        "staged_tool_unavailable: change_set=%s error=%s",
                        change.change_set_id, type(exc).__name__,
                    )
                    staged_tool = None
                if isinstance(staged_tool, dict):
                    staged_name = staged_tool.get("name")
                    if isinstance(staged_name, str) and staged_name:
                        result["tool_name"] = staged_name
            if change.tool_target in _CAD_PACKAGE_ROOTS:
                self._verified_record_fields(change, set())
                result["package_path"] = receipt["package_path"]
                manifest = self._staged_tool(change)
                # Plugins report the reviewed package. Its digest can differ from the preview.
                publication = result.get("publication", {})
                digest = publication.get("package_digest")
                if change.state is ChangeState.PUBLISHED and digest:
                    from branch_tools import run_receipts, sync_receipts

                    try:
                        branch = run_receipts.stage_view(
                            self.store, change.tenant_id, publication["name"], publication["version"], digest,
                            viewer_subject=viewer_subject,
                        )
                    except Exception as exc:
                        _LOG.warning("run_receipt_read_unavailable: exception=%s", type(exc).__name__)
                        branch = None
                    if branch is None:
                        branch = sync_receipts.latest(
                            self.store, change.tenant_id, publication["name"], publication["version"], digest,
                        )
                    if branch is not None:
                        result["branch"] = branch
                branch_result: dict[str, Any] = {"branch_package": manifest}
                if model_id is not None:
                    branch_result["model_id"] = model_id
                result["result"] = branch_result
            elif staged_tool is not None:
                tool = self._decorate_stage_tool(change, staged_tool)
                studio_result: dict[str, Any] = {"tool": self._with_tool_model(tool, model_id)}
                if model_id is not None:
                    studio_result["model_id"] = model_id
                result["result"] = studio_result
        elif status == "failed":
            reason_code = change.stage_error_code or "customization_stage_failed"
            message = change.stage_error_message
            if not isinstance(message, str) or not message:
                message = CUSTOMIZATION_ERROR_MESSAGES.get(reason_code)
            result["error"] = {
                "reason_code": reason_code,
                "retryable": bool(change.stage_error_retryable),
                **({"message": message} if isinstance(message, str) and message else {}),
            }
            if reason_code == "customization_author_job_failed":
                result["error"].update(self.provider_limit(message, change.updated_at) or {})
        return result

    @staticmethod
    def _staged_tool(change: ChangeSet) -> dict[str, Any]:
        """Read the authored tool from the receipt-bound commit, never main."""
        template_pkg = CustomizationService._template_stage_package(change)
        if template_pkg is not None:
            _, files = template_pkg
            return json.loads(files["tool.json"].decode("utf-8"))
        if change.tool_target in _CAD_PACKAGE_ROOTS:
            package = CustomizationService._branch_receipt_fields(change)["package_path"]
            return json.loads(_git_blob(
                _bare_repo(change.tenant_id), f"{change.staged_commit}:{package}/tool.json"
            ))
        try:
            bare = _bare_repo(change.tenant_id)
            staged_registry = json.loads(_git_blob(
                bare,
                f"{change.staged_commit}:registry.json",
            ).decode("utf-8"))
            base_registry = json.loads(_git_blob(
                bare,
                f"{change.base_commit}:registry.json",
            ).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CustomizationServiceError("invalid_staged_catalog", 502) from exc
        staged_tools = staged_registry.get("tools") if isinstance(staged_registry, dict) else None
        base_tools = base_registry.get("tools") if isinstance(base_registry, dict) else None
        if not isinstance(staged_tools, list) or not isinstance(base_tools, list):
            raise CustomizationServiceError("invalid_staged_catalog", 502)
        staged_by_name = {
            item.get("name"): item for item in staged_tools
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
        if change.change_kind == "revise":
            tool = staged_by_name.get(change.target_tool_name)
        else:
            base_names = {
                item.get("name") for item in base_tools
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            }
            added = [
                item for name, item in staged_by_name.items()
                if name not in base_names
            ]
            tool = added[0] if len(added) == 1 else None
        if not isinstance(tool, dict):
            raise CustomizationServiceError("invalid_staged_catalog", 502)
        return dict(tool)

    # The only harness failure messages that may cross the boundary VERBATIM.
    # The harness's catch-all 500 serializes raw exception messages (only its
    # stderr copy is token-redacted), so an arbitrary message can carry a
    # credential fragment, internal URL, or path — length and printable-char
    # filtering are not secret redaction (sol-critic, PR #553). These full-match
    # patterns pin the deliberate, authored Agent SDK terminal failures
    # (agentSdkRunner.ts); anything else surfaces as reason_code only, and the
    # full text stays in the harness's own log for operators.
    _SDK_LIMIT = re.compile(
        r"Agent SDK rate limited(?: \(retry after ~?([0-9]{1,9})s\)| \(retry horizon unknown\))?"
    )

    @classmethod
    def provider_limit(cls, reason, observed_at=None):
        """Decode only pinned SDK failures or our normalized stored refusal."""
        if not isinstance(reason, str):
            return None
        primary, _, notice = reason.partition(" This build waited in line,")
        match = cls._SDK_LIMIT.fullmatch(primary)
        stored = re.fullmatch(r"(llm_rate_limited|llm_quota_exhausted)(?::([0-9]{1,9}))?", primary)
        if not match and not stored and primary != "Agent SDK auth failure: billing_error":
            return None
        code = stored[1] if stored else "llm_rate_limited" if match else "llm_quota_exhausted"
        seconds = stored[2] if stored else match[1] if match else None
        fields = {"provider_limit": code, "message": "Workspace usage limit reached. Try again later."}
        if seconds:
            try:
                base = datetime.fromisoformat(observed_at.replace("Z", "+00:00")) if observed_at else datetime.now(timezone.utc)
                fields["reset_at"] = (base + timedelta(seconds=int(seconds))).isoformat()
            except (AttributeError, TypeError, ValueError, OverflowError):
                pass
        if notice:
            fields["without_services"] = True
        return fields

    _BUILD_TOKEN_LIMIT = "This build exceeded its token limit."
    _SAFE_HARNESS_REASONS = (
        re.compile(r"(?:OpenAI|Gateway) tool building is staging-only"),
        re.compile(re.escape(_BUILD_TOKEN_LIMIT)),
        re.compile(r"Provider spend cap not configured\."),
        re.compile(
            r"Agent SDK auth failure: "
            r"(?:authentication_failed|oauth_org_not_allowed|billing_error)"
        ),
        _SDK_LIMIT,
        re.compile(
            r"Agent SDK spend cap exceeded "
            r"\(turns=\d+ > \d+ or cost-tokens=\d+ > \d+\)"
        ),
    )

    @classmethod
    def _harness_job_failure(cls, response: Any, *, target: str | None = None) -> tuple[bool, str | None]:
        """Classify an error response: (harness answered, tenant-safe reason).

        DETECTION and SURFACING are deliberately separate (sol-critic round 2,
        PR #553). A parseable JSON error body carrying a string message means
        the harness was reachable and ANSWERED: the authoring job itself
        failed, terminally — regardless of whether its message is safe to
        show. That is distinct from a transport failure, where nothing about
        the job is known and retrying is honest.

        The reason is non-None only when it may cross the tenant boundary:
        either the body's shape marks a deliberate harness refusal
        (grant_required / llm_quota_exhausted), or the message full-matches a
        pinned safe pattern. An answered failure with an unpinned message is
        (True, None): terminal, surfaced as reason_code only.
        """
        try:
            body = response.json()
        except Exception:  # noqa: BLE001 - unparseable body: not a harness answer
            return False, None
        if not isinstance(body, dict):
            return False, None
        error = body.get("error")
        if isinstance(error, dict) and "reason" in error:
            return True, cls._branch_failure_message(error["reason"], target=target)
        detail = error if isinstance(error, dict) else {}
        code = body.get("errorCode") or body.get("error_code") or detail.get("error_code")
        if getattr(response, "status_code", None) == 503 and code == "local_model_unavailable":
            return True, "The local model went offline. Retry the same request when it is back online."
        if getattr(response, "status_code", None) == 429 and code not in ("llm_quota_exhausted", "llm_rate_limited"):
            pinned = detail.get("message", body.get("message"))
            if isinstance(pinned, str) and cls._SDK_LIMIT.fullmatch(pinned):
                return True, pinned
            code = "llm_rate_limited"
        if code in ("llm_quota_exhausted", "llm_rate_limited"):
            seconds = body.get("retry_after_s", detail.get("retry_after_s"))
            if type(seconds) in (float, int) and 0 <= seconds <= 999999999:
                return True, f"{code}:{math.ceil(seconds)}"
            return True, code
        message = None
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            message = error["message"]
        elif isinstance(body.get("message"), str):
            # The harness quota refusal carries its message at the top level.
            message = body["message"]
        if not isinstance(message, str) or not message:
            return False, None
        cleaned = " ".join(
            "".join(ch if ch.isprintable() else " " for ch in message).split()
        )[:300]
        if not cleaned:
            return True, None
        # Only an explicit grant refusal can carry authored free text.
        if body.get("grant_required") is True:
            return True, cleaned
        if len(message) <= 300 and any(p.fullmatch(message) for p in cls._SAFE_HARNESS_REASONS):
            return True, cleaned
        return True, None

    @staticmethod
    def _branch_failure_message(reason: Any, *, target: str | None = None) -> str | None:
        if not isinstance(reason, dict):
            return None
        code = reason.get("code")
        host = {"archicad": "Archicad", "revit": "Revit"}.get(target, "Branch")
        if code == "branch_revision_target_missing" and reason.keys() == {"code"}:
            return "The Branch tool to revise has no published version to start from."
        turns = reason.get("turns")
        if type(turns) is not int or not 0 <= turns <= 10000:
            return None
        if code == "branch_author_unsuccessful" and reason.keys() == {"code", "turns"}:
            return f"The {host} author session did not finish successfully (turns={turns})."
        attempts = reason.get("submit_calls")
        if type(attempts) is not int or not 0 <= attempts <= 10000:
            return None
        counts = f"(turns={turns}, submit attempts={attempts})."
        if code == "branch_author_no_submission" and reason.keys() == {"code", "turns", "submit_calls"}:
            return f"The {host} author session ended without submitting a package {counts}"
        rule = reason.get("rule")
        if (code == "branch_author_package_refused" and reason.keys() == {"code", "turns", "submit_calls", "rule"}
                and isinstance(rule, str) and re.fullmatch(r"V[1-9][0-9]?", rule)):
            return f"The {host} author's last package submission was refused by rule {rule} {counts}"
        return None

    def _harness_stage(
        self, tenant_id: str, description: str, change: ChangeSet, *,
        budget_usd: Decimal | None = None,
        credential_grant: dict[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        # Only dedicated turns outside build authority retain their original
        # live (non-CAD) or services-disabled (ended CAD) dispatch checks.
        build_authority = None
        if self is not None and tenant_id == change.tenant_id:
            import build_stage_authority
            if build_stage_authority.eligible(change):
                build_authority = build_stage_authority.mint(self, change, dispatch=True)
        active_subject = None if build_authority else deps.active_stage_author_subject(
            tenant_id, change.authority_session_id, change.authority_turn_id,
        )
        without_services = False
        if build_authority is None and (
            tenant_id != change.tenant_id
            or not active_subject
            or active_subject != change.author_subject
        ):
            import customization_stage_grants
            if (tenant_id == change.tenant_id and not active_subject and self is not None
                    and customization_stage_grants.ttl_s() is not None):
                without_services = True
            else:
                exc = CustomizationServiceError("stage_authority_invalid", 409)
                exc.harness_not_called = True
                raise exc
        url, secret = _harness_config()
        if not url:
            exc = CustomizationServiceError("customization_harness_unavailable", 503)
            exc.harness_not_called = True
            raise exc
        revision_base = None
        target = getattr(change, "tool_target", None)
        prompt, create_name = _stage_request_details(change)
        if create_name is not None:
            description = prompt
        tool_name = _stage_tool_name(change, create_name)
        if target == "revit" and change.target_tool_name:
            revision_base = self._revit_revision_base(change.tenant_id, change.target_tool_name)
        if target == "branch" and change.target_tool_name:
            revision_base = self._branch_revision_base(change.tenant_id, change.base_commit, change.target_tool_name)
        # Last read before the request: a Stop or withdraw that landed during
        # the URL and revision-base work still refuses this build.
        import customization_stage_grants
        if (self is not None and target in _CAD_PACKAGE_ROOTS
                and customization_stage_grants.ttl_s() is not None):
            try:
                grant = self.store.get_stage_grant(tenant_id, change.change_set_id)
            except Exception as exc:
                refusal = CustomizationServiceError("stage_grant_refused", 409)
                refusal.harness_not_called = True
                raise refusal from exc
            if grant is not None and grant["revoked_ms"] is not None:
                code = "stage_grant_cancelled" if grant["revoked_reason"] == "cancelled" else "stage_grant_withdrawn"
                refusal = CustomizationServiceError(code, 409)
                refusal.harness_not_called = True
                raise refusal
        if without_services:
            customization_stage_grants.admit(self, change, change.stage_lease_owner)
        if build_authority is None:
            import build_stage_authority
            build_stage_authority.path_line(
                "without_services" if without_services else "live_turn", change)
        try:
            import requests
            author_model = author_model_from_grant(credential_grant)
            wire_description = description
            if change.authority_session_id and change.authority_turn_id:
                try:
                    import drawing_profile
                    import project_execution_context

                    state = project_execution_context.drawing_state(
                        change.authority_session_id,
                        build_authority or change.authority_turn_id,
                        tenant_id,
                    )
                    profile = (state.get("summary") or {}).get("profile") if isinstance(state, dict) else None
                    if isinstance(profile, dict) and profile.get("counts"):
                        facts = drawing_profile.format_drawing_facts(profile)
                        if facts and "Drawing facts:" not in wire_description:
                            wire_description = f"{wire_description}\n\n{facts}"
                except Exception:  # noqa: BLE001 - drawing facts are additive context, never block staging
                    pass
            import studio_paid_turns
            # The org's own OpenRouter key, or Leaf's platform key ONLY while
            # the authority turn holds an open free AI grant hold. The hold is
            # keyed by the real authority turn, never a plan build's minted
            # stage authority id, so a plan-bound build keeps the turn's route.
            gateway_headers = studio_paid_turns.author_gateway_headers(
                tenant_id, change.authority_session_id, change.authority_turn_id)
            response = requests.post(
                f"{url}/author/stage", timeout=_harness_stage_timeout_s(),
                headers={
                    "X-Harness-Secret": secret,
                    **gateway_headers,
                    **({"X-Author-Services": "none"} if without_services else {
                        "X-Authority-Session-Id": change.authority_session_id,
                        "X-Authority-Turn-Id": build_authority or change.authority_turn_id,
                    } if change.authority_session_id and change.authority_turn_id else {}),
                },
                json={"tenant_id": tenant_id, "description": wire_description, "changeSetId": change.change_set_id,
                      "expectedBaseSha": change.base_commit, "platformRelease": change.desired_platform_release,
                      "workspaceContractDigest": change.workspace_contract_digest,
                      "idempotencyKey": change.idempotency_key,
                      **({"toolName": tool_name} if tool_name is not None else {}),
                      **({"target": target} if target in _CAD_PACKAGE_ROOTS else {}),
                      **({"revisionBaseCommit": revision_base[1]} if revision_base else {}),
                      **({"targetToolName": getattr(change, "target_tool_name", None)}
                         if getattr(change, "target_tool_name", None) else {}),
                      # Per-turn USD cap and BYO grant: wire only, never logged,
                      # never stored on the change set.
                      **({"budget_usd": float(budget_usd)} if budget_usd is not None else {}),
                      **({"credential_grant": credential_grant}
                         if credential_grant is not None else {}),
                      # The turn's pinned author model (guest trial: cfg.model).
                      **({"model": author_model} if author_model is not None else {})},
            )
            if getattr(response, "status_code", None) == 409:
                try:
                    refusal = response.json()
                except Exception:
                    refusal = None
                if (isinstance(refusal, dict)
                        and isinstance(refusal.get("error"), dict)
                        and refusal["error"].get("message") == "staging base no longer matches main"):
                    raise StageBaseMismatchError()
            response.raise_for_status()
            body = response.json()
            if target == "branch":
                _record_provider_author_turns(tenant_id, change, body, failed=False)
        except StageBaseMismatchError:
            raise
        except Exception as exc:
            response = getattr(exc, "response", None)
            spent = None
            exhausted = False
            failed_error = None
            if response is not None:
                try:
                    failed_body = response.json()
                except Exception:  # noqa: BLE001 - an unparseable body reports no spend
                    failed_body = None
                if target == "branch":
                    _record_provider_author_turns(tenant_id, change, failed_body, failed=True)
                spent = _author_cost_usd(failed_body)
                failed_error = failed_body.get("error") if isinstance(failed_body, dict) else None
                # Money path (F13), fails toward charging: $0 only for a refusal that is
                # positively pre-model. The harness reports metered spend (or an explicit
                # 0 when no model step ran) on its own failures; a figure it reported
                # always wins. Without one, only the pre-model refusal statuses settle at
                # $0. A 422 without a figure, a 5xx, a timeout or a body marked
                # author_spend_unknown stays unknown, so the turn meter charges the
                # held sub-budget exactly as before F13.
                status_code = getattr(response, "status_code", None)
                spend_unknown = (isinstance(failed_body, dict)
                                 and failed_body.get("author_spend_unknown") is True)
                if (budget_usd is not None and spent is None and not spend_unknown
                        and status_code in _HARNESS_PRE_MODEL_REFUSAL_STATUSES):
                    spent = 0.0
                exhausted = (getattr(response, "status_code", None) == 402
                             and isinstance(failed_error, dict)
                             and failed_error.get("message") == "author_budget_exhausted")
            if (getattr(response, "status_code", None) == 409 and isinstance(failed_error, dict)
                    and failed_error.get("code") == "tenant_repo_busy"):
                # Another job holds this tenant's repository (the harness lease is taken
                # before any model step). Contention, never a terminal authoring failure:
                # the worker defers it and a synchronous caller sees "busy, try again".
                busy = CustomizationServiceError(
                    "customization_tenant_repo_busy", 409,
                    diagnostic_code="harness_stage_job_failed", cause=exc,
                )
                if spent is not None:
                    busy.author_cost_usd = spent
                raise busy from exc
            if exhausted:
                error = CustomizationServiceError(
                    "author_budget_exhausted", 402,
                    diagnostic_code="harness_stage_job_failed", cause=exc,
                )
                if spent is not None:
                    error.author_cost_usd = spent
                raise error from exc
            # Class-qualified: _harness_stage is also exercised unbound
            # (self=None), a convention test_customization_refusal_observability
            # pins for studio requests.
            answered, reason = (
                CustomizationService._harness_job_failure(response, target=target)
                if response is not None else (False, None)
            )
            if answered:
                # The harness answered with its own failure reason: the
                # authoring JOB failed terminally. Filing it as "unavailable"
                # would defer and re-run authoring for minutes while the
                # workspace shows nothing, so this raises a distinct code the
                # worker fails immediately, carrying the harness's reason for
                # stage status to surface.
                error = CustomizationServiceError(
                    "customization_author_job_failed", 422 if reason == CustomizationService._BUILD_TOKEN_LIMIT else 502,
                    diagnostic_code="harness_stage_job_failed", cause=exc,
                )
                if without_services:
                    notice = (
                        "This build waited in line, so it ran without connected services. "
                        "If it needs one, ask again when the line is short."
                    )
                    prefix = (reason or "")[:500 - len(notice) - 1].rstrip()
                    reason = f"{prefix} {notice}" if prefix else notice
                error.harness_reason = reason
                if target in _CAD_PACKAGE_ROOTS and response.status_code == 422:
                    refusal = response.json().get("error")
                    if isinstance(refusal, dict):
                        self._record_compile_attempts(change, refusal.get("compile"), staged_commit=None)
                if spent is not None:
                    error.author_cost_usd = spent
                raise error from exc
            unavailable = CustomizationServiceError(
                "customization_harness_unavailable", 503,
                diagnostic_code="harness_stage_failed", cause=exc,
            )
            if spent is not None:
                unavailable.author_cost_usd = spent
            raise unavailable from exc
        if not isinstance(body, Mapping):
            raise CustomizationServiceError(
                "invalid_staged_receipt", 502,
                diagnostic_code="staged_receipt_not_a_mapping",
            )
        receipt = body.get("receipt")
        if isinstance(receipt, Mapping):
            validated_commit = None
            if target in _CAD_PACKAGE_ROOTS and "compile_attempts" in body:
                validated_commit = self._validate_receipt(receipt, change)["staged_commit"]
                self._record_compile_attempts(change, body, staged_commit=validated_commit)
            model_id = self._telemetry_model_id(body)
            if model_id is not None:
                if validated_commit is None:
                    validated_commit = self._validate_receipt(receipt, change)["staged_commit"]
                self._record_stage_model(change, model_id, staged_commit=validated_commit)
        return body

    @staticmethod
    def _telemetry_model_id(body: Any) -> str | None:
        if not isinstance(body, Mapping):
            return None
        telemetry = body.get("telemetry")
        if not isinstance(telemetry, Mapping):
            return None
        models = telemetry.get("models")
        if isinstance(models, list):
            for item in models:
                cleaned = clean_model_id(item)
                if cleaned is not None:
                    return cleaned
        for key in ("model_id", "model"):
            cleaned = clean_model_id(telemetry.get(key))
            if cleaned is not None:
                return cleaned
        return None

    @staticmethod
    def _with_tool_model(tool: Mapping[str, Any], model_id: str | None) -> dict[str, Any]:
        decorated = dict(tool)
        if model_id is None:
            return decorated
        provenance = dict(decorated["provenance"]) if isinstance(decorated.get("provenance"), Mapping) else {}
        provenance.setdefault("model_id", model_id)
        decorated["provenance"] = provenance
        return decorated

    def _stage_model(self, change: ChangeSet) -> str | None:
        getter = getattr(self.store, "get_stage_model", None)
        if not callable(getter) or not change.staged_commit:
            return None
        return getter(
            tenant_id=change.tenant_id,
            change_set_id=change.change_set_id,
            staged_commit=change.staged_commit,
        )

    def _record_stage_model(
        self, change: ChangeSet, model_id: str | None, *, staged_commit: str,
    ) -> None:
        if model_id is None:
            return
        recorder = getattr(self.store, "record_stage_model", None)
        if callable(recorder):
            recorder(change, model_id, staged_commit=staged_commit)

    def _record_compile_attempts(
        self, change: ChangeSet, body: Any, *, staged_commit: str | None,
    ) -> None:
        summary = self._compile_summary_json(body, change.tool_target)
        if summary is not None:
            self.store.record_compile_summary(change, summary, staged_commit=staged_commit)

    @staticmethod
    def _compile_summary_json(body: Any, target: str | None = None) -> str | None:
        if not isinstance(body, Mapping) or "compile_attempts" not in body:
            return None
        attempts = body["compile_attempts"]
        if not _valid_compile_attempts(attempts, target):
            _LOG.warning("invalid_compile_attempts")
            return None
        if target in ("archicad", "revit"):
            attempts = [
                {**attempt, "diagnostics": [
                    {"code": item["code"] if _ARCHICAD_DIAGNOSTIC_CODE.fullmatch(item["code"]) else "unparsed",
                     "file": item["file"] if _DIAGNOSTIC_FILE.fullmatch(item["file"]) else "unknown",
                     "line": item["line"]}
                    for item in attempt["diagnostics"]
                ]}
                for attempt in attempts
            ]
        return json.dumps(attempts)

    def _validate_receipt(self, body: Mapping[str, Any], change: ChangeSet) -> dict[str, Any]:
        fields = {"contract", "tenant_id", "change_set_id", "state", "base_commit", "staged_commit", "catalog_digest", "platform_release", "workspace_contract_digest", "idempotency_key"}
        if change.tool_target in _CAD_PACKAGE_ROOTS:
            fields |= {"target", "package_path", "package_files"}
            package_path, package_files = body.get("package_path"), body.get("package_files")
            if (body.get("target") != change.tool_target or not isinstance(package_path, str)
                    or not _valid_cad_package_path(package_path, change.tool_target)
                    or not isinstance(package_files, list) or not 1 <= len(package_files) <= 64
                    or any(not isinstance(path, str) or not path.startswith(package_path + "/")
                           for path in package_files)
                    or len(set(package_files)) != len(package_files)):
                raise CustomizationServiceError("invalid_staged_receipt", 502)
            _, create_name = _stage_request_details(change)
            expected_name = _stage_tool_name(change, create_name)
            if expected_name is not None and package_path.split("/", 1)[1] != expected_name:
                raise CustomizationServiceError("plan_binding_mismatch", 422)
        if set(body) != fields or any(body.get(k) != v for k, v in {
            "contract": CONTRACT, "tenant_id": change.tenant_id, "change_set_id": change.change_set_id,
            "state": "staged", "base_commit": change.base_commit, "platform_release": change.desired_platform_release,
            "workspace_contract_digest": change.workspace_contract_digest, "idempotency_key": change.idempotency_key,
        }.items()):
            raise CustomizationServiceError("invalid_staged_receipt", 502)
        for key, length in (("staged_commit", 40), ("catalog_digest", 64), ("workspace_contract_digest", 64)):
            value = body.get(key)
            if not isinstance(value, str) or len(value) != length or value.lower() != value:
                raise CustomizationServiceError("invalid_staged_receipt", 502)
            try: int(value, 16)
            except ValueError: raise CustomizationServiceError("invalid_staged_receipt", 502)
        return dict(body)

    def _verify_bound_stage_policy(
        self, change: ChangeSet, body: Mapping[str, Any] | None = None
    ) -> tuple[str, ...]:
        """Validate, and hand back the changed paths the validation already read.

        Returning them costs nothing (the ``diff-tree`` has already run) and
        saves ``_receipt`` a second subprocess per staged change just to stamp
        the change class.
        """
        if change.tool_target in _CAD_PACKAGE_ROOTS:
            receipt = body.get("receipt") if body is not None else self._raw_receipt(change)
            changed, _ = self._verify_branch_stage_policy(change, receipt)
            return changed
        removal = self.store.get_removal_request(
            tenant_id=change.tenant_id, change_set_id=change.change_set_id
        )
        bindings = self._inherited_record_fields(change, {change.change_set_id})
        if not bindings and change.request_graph_input is None:
            if removal is None:
                return self._verify_stage_policy(change, body)
            return self._verify_stage_policy(
                change, body, removal_target=removal["target_tool_name"]
            )
        if removal is None:
            return self._verify_stage_policy(change, body, graph_bindings=bindings)
        return self._verify_stage_policy(
            change, body, removal_target=removal["target_tool_name"],
            graph_bindings=bindings,
        )

    @staticmethod
    def _branch_receipt_fields(change: ChangeSet) -> dict[str, Any]:
        """Reconstruct CAD package receipt fields from the immutable staged Git tree."""
        template_pkg = CustomizationService._template_stage_package(change)
        if template_pkg is not None:
            name, files = template_pkg
            root = _CAD_PACKAGE_ROOTS.get(change.tool_target)
            package_path = f"{root}/{name}" if root else ""
            if not _valid_cad_package_path(package_path, change.tool_target):
                raise CustomizationServiceError("invalid_staged_paths", 422)
            return {
                "target": change.tool_target,
                "package_path": package_path,
                "package_files": sorted(f"{package_path}/{rel}" for rel in files),
            }
        bare = _bare_repo(change.tenant_id)
        changed = [path for path in _git(
            bare, "diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", "-z",
            change.base_commit, change.staged_commit or "",
        ).split("\0") if path]
        roots = {"/".join(path.split("/")[:2]) for path in changed}
        if len(roots) != 1:
            raise CustomizationServiceError("invalid_staged_paths", 422)
        package_path = next(iter(roots))
        if (not _valid_cad_package_path(package_path, change.tool_target)
                or any(not path.startswith(package_path + "/") for path in changed)):
            raise CustomizationServiceError("invalid_staged_paths", 422)
        files = [path for path in _git(
            bare, "ls-tree", "-r", "--name-only", "-z", change.staged_commit or "",
            "--", package_path + "/",
        ).split("\0") if path]
        return {"target": change.tool_target, "package_path": package_path, "package_files": sorted(files)}

    def _revit_revision_base(
        self, tenant_id: str, name: str | None, *, allow_missing: bool = False,
    ) -> tuple[str, str] | None:
        """Bind the editable Git source to the latest visible tenant publication."""
        missing = CustomizationServiceError("branch_revise_target_missing", 404)
        if not name or not customization_flags.plugin_builder_enabled(tenant_id):
            raise missing
        try:
            catalog = tenant_catalog.list_tool_versions(
                os.environ["LEAF_TENANT_TOOLS_DIR"], tenant_id, name, target="revit")
            rows = self.store.list_published_branch_change_sets(
                tenant_id=tenant_id, tool_name=name, target="revit")
        except (KeyError, sqlite3.DatabaseError, PostgresError, OSError, tenant_catalog.TenantCatalogError) as exc:
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc
        latest = next(iter(catalog["versions"]), None)
        if catalog["pinned_version"] and (not latest or catalog["pinned_version"] != latest["version"]):
            raise CustomizationServiceError("stale_base", 409)
        package = f"revit-tools/{name}"
        candidates = [row for row in rows if row.tenant_id == tenant_id and row.tool_target == "revit"
                      and re.fullmatch(r"[0-9a-f]{40}", row.staged_commit or "")]
        kinds = _git_object_types(_bare_repo(tenant_id), [f"{row.staged_commit}:{package}" for row in candidates])
        for row, kind in zip(candidates, kinds):
            if kind != "tree" or self._branch_receipt_fields(row)["package_path"] != package:
                continue
            if not latest:
                raise missing
            result = self._published_branch_result(row)
            if result["version"] == latest["version"] and result["package_digest"] == latest["package_digest"]:
                return row.change_set_id, row.staged_commit
        if allow_missing and not latest:
            return None
        raise missing

    def _branch_revision_base(self, tenant_id: str, base_commit: str, name: str) -> tuple[str, str] | None:
        bare = _bare_repo(tenant_id)
        package = f"branch-tools/{name}"
        path = f"{package}/tool.json"
        missing = CustomizationServiceError("revision_target_missing", 422)
        try:
            entry = _git(bare, "ls-tree", base_commit, "--", path)
        except CustomizationServiceError as exc:
            raise missing from exc
        if re.fullmatch(r"[0-7]+ blob [0-9a-f]+\t" + re.escape(path), entry):
            return None
        try:
            published = self.store.list_published_branch_change_sets(tenant_id=tenant_id, tool_name=name)
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc
        except ValueError as exc:
            raise missing from exc
        for row in published:
            if row.tenant_id != tenant_id:
                continue
            try:
                fields = self._branch_receipt_fields(row)
            except CustomizationServiceError:
                continue
            if fields["package_path"] != package:
                continue
            try:
                manifest = json.loads(_git_blob(bare, f"{row.staged_commit}:{path}"))
            except (CustomizationServiceError, ValueError, RecursionError) as exc:
                raise missing from exc
            if (row.staged_commit and isinstance(manifest, dict) and manifest.get("name") == name
                    and manifest.get("entry") == "main.csx" and isinstance(manifest.get("provenance"), dict)
                    and manifest["provenance"].get("author") == "agent" and isinstance(manifest.get("version"), str)
                    and _BRANCH_VERSION.fullmatch(manifest["version"])):
                return row.change_set_id, row.staged_commit
            raise missing
        raise missing

    def _published_branch_package_exists(self, tenant_id: str, bare: Path, name: str) -> bool:
        """Whether a published Branch change set staged the package branch-tools/<name>.

        list_published_branch_change_sets(tool_name=...) also returns every published
        CREATE (target_tool_name IS NULL), whatever tool it built, so a row's presence is
        not existence. This applies the package match _branch_revision_base applies: a
        row counts only when its staged package path is branch-tools/<name>. One batched
        git lookup drops rows whose staged tree has no such directory before the
        per-row receipt read, so the cost stays one subprocess for unrelated rows.
        A row whose staged paths are malformed (422) is skipped, as
        _branch_revision_base skips it; a git or store failure raises (fails closed).
        """
        package = f"{_CAD_PACKAGE_ROOTS['branch']}/{name}"
        published = self.store.list_published_branch_change_sets(tenant_id=tenant_id, tool_name=name)
        rows = [row for row in published
                if row.tenant_id == tenant_id and isinstance(row.staged_commit, str)
                and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", row.staged_commit)]
        kinds = _git_object_types(bare, [f"{row.staged_commit}:{package}" for row in rows])
        for row, kind in zip(rows, kinds):
            if kind != "tree":
                continue
            try:
                fields = self._branch_receipt_fields(row)
            except CustomizationServiceError as exc:
                if exc.status_code >= 500:
                    raise
                continue
            if fields["package_path"] == package:
                return True
        return False

    def _plan_off_revise_target_exists(
        self, tenant_id: str, base: str, target: str | None, name: str, idempotency_key: str,
    ) -> bool:
        """Whether a Plan-off target_tool_name names a tool the tenant's catalog holds.

        Reads only, before any reservation or charge. A Studio tool exists when the base
        registry.json lists it (the catalog a revise is validated against); a Branch tool
        exists when the base tree holds its package or a published change set staged that
        exact package (the match _branch_revision_base makes; an unrelated published create
        is not this tool). A replay keeps the kind it was first
        reserved with. Fails closed: any read failure raises the retryable
        customization_stage_queue_unavailable, never a guessed create.
        """
        try:
            try:
                reserved = self.store.get_change_set_by_idempotency(
                    tenant_id=tenant_id, idempotency_key=idempotency_key,
                )
            except ChangeSetNotFoundError:
                reserved = None
            if reserved is not None:
                return reserved.change_kind == "revise" and reserved.target_tool_name == name
            bare = _bare_repo(tenant_id)
            if target in _CAD_PACKAGE_ROOTS:
                path = f"{_CAD_PACKAGE_ROOTS[target]}/{name}/tool.json"
                entry = _git(bare, "ls-tree", base, "--", path)
                if re.fullmatch(r"[0-7]+ blob [0-9a-f]+\t" + re.escape(path), entry):
                    return True
                if target == "revit":
                    return self._revit_revision_base(tenant_id, name, allow_missing=True) is not None
                if target == "archicad":
                    return False
                return self._published_branch_package_exists(tenant_id, bare, name)
            registry = json.loads(_git_blob(bare, f"{base}:registry.json"))
            tools = registry.get("tools") if isinstance(registry, dict) else None
            if not isinstance(tools, list):
                raise ValueError("base registry has no tools list")
            return any(isinstance(item, dict) and item.get("name") == name for item in tools)
        except (CustomizationServiceError, ToolRecordFieldError, sqlite3.DatabaseError, PostgresError,
                OSError, RuntimeError, ValueError, RecursionError) as exc:
            code = getattr(exc, "diagnostic_code", None)
            _LOG.warning(
                "plan_off_catalog_read_failed: tenant_id=%s detail=%s exception=%s",
                tenant_id, code if isinstance(code, str) else "-", type(exc).__name__,
            )
            raise CustomizationServiceError(
                "customization_stage_queue_unavailable", 503,
                diagnostic_code=code if isinstance(code, str) else None, cause=exc,
            ) from exc

    def _planned_create_is_published(self, tenant_id: str, base: str, name: str, idempotency_key: str) -> bool:
        """Whether a planned branch create names a tool already published for the tenant.

        Reads only, before any reservation or charge, and never refuses a stage: any
        failure to run the lookup (an unconfigured or unavailable tenant repository,
        store or catalog) reads as "not published", so the create stays a create exactly
        as before R2-H. A replay keeps the kind it was first reserved with, so publishing
        the same name in between cannot turn an idempotent retry into a replay mismatch.
        """
        try:
            try:
                reserved = self.store.get_change_set_by_idempotency(
                    tenant_id=tenant_id, idempotency_key=idempotency_key,
                )
            except ChangeSetNotFoundError:
                reserved = None
            if reserved is not None:
                return reserved.change_kind == "revise" and reserved.target_tool_name == name
            # None means the base catalog already holds the package: branch_tool_exists applies.
            return self._branch_revision_base(tenant_id, base, name) is not None
        except Exception as exc:
            code = getattr(exc, "code", None)
            if code != "revision_target_missing":
                _LOG.warning(
                    "planned_create_lookup_unavailable: code=%s exception=%s",
                    code if isinstance(code, str) else "-", type(exc).__name__,
                )
            return False

    def _published_branch_seed(self, change: ChangeSet, bare: Path, package_path: str) -> str:
        missing = CustomizationServiceError("branch_revise_target_missing", 404)
        try:
            parents = _git(bare, "rev-list", "--parents", "-n", "1", change.staged_commit or "").split()
            if len(parents) != 2:
                raise ValueError("expected one seed parent")
            seed = parents[1]
            if _git(bare, "rev-list", "--parents", "-n", "1", seed).split() != [seed, change.base_commit]:
                raise ValueError("seed must descend directly from the base")
            # Whitespace is significant in NUL-delimited Git paths.
            paths = [path for path in _git(
                bare, "diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", "-z",
                change.base_commit, seed, strip=False,
            ).split("\0") if path]
            if not paths or any(not p.startswith(package_path + "/") for p in paths):
                raise ValueError("seed must introduce only the revision package")
            tree = _git(bare, "rev-parse", f"{seed}:{package_path}")
            if change.tool_target == "revit":
                current = self._revit_revision_base(change.tenant_id, change.target_tool_name)
                # After publication the catalog identifies this revision, while its
                # seed still identifies the predecessor. Bind author reads to the
                # exact visible, digest-verified publication. Keep the original
                # seed for the provenance and version checks below.
                if change.state is ChangeState.PUBLISHED:
                    if current != (change.change_set_id, change.staged_commit):
                        raise CustomizationServiceError("stale_base", 409)
                elif tree != _git(bare, "rev-parse", f"{current[1]}:{package_path}"):
                    raise CustomizationServiceError("stale_base", 409)
                return seed
            published = self.store.list_published_branch_change_sets(
                tenant_id=change.tenant_id, tool_name=change.target_tool_name,
            )
        except CustomizationServiceError as exc:
            if exc.code == "stale_base":
                raise
            raise missing from exc
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError, ValueError) as exc:
            raise missing from exc
        for row in published:
            if row.tenant_id != change.tenant_id or row.change_set_id == change.change_set_id or not row.staged_commit:
                continue
            try:
                if tree == _git(bare, "rev-parse", f"{row.staged_commit}:{package_path}"):
                    return seed
            except CustomizationServiceError:
                continue
        raise missing

    def _verify_branch_stage_policy(
        self, change: ChangeSet, receipt: Mapping[str, Any],
    ) -> tuple[tuple[str, ...], dict[str, bytes]]:
        receipt = self._validate_receipt(receipt, change)
        if change.tool_target == "revit" and change.change_kind != ("revise" if change.target_tool_name else "create"):
            raise CustomizationServiceError("branch_target_mismatch", 422)
        if change.tool_target == "archicad" and (change.change_kind != "create" or change.target_tool_name):
            raise CustomizationServiceError(f"{change.tool_target}_create_only", 422)
        bare = _bare_repo(change.tenant_id)
        package_path = receipt["package_path"]
        changed = tuple(path for path in _git(
            bare, "diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", "-z",
            change.base_commit, change.staged_commit or "",
        ).split("\0") if path)
        if not changed or any(not path.startswith(package_path + "/") for path in changed):
            raise CustomizationServiceError("invalid_staged_paths", 422)
        entries = {}
        for entry in _git(
            bare, "ls-tree", "-r", "-z", change.staged_commit or "", "--", package_path + "/",
        ).split("\0"):
            if not entry:
                continue
            metadata, _, path = entry.partition("\t")
            mode, kind, oid = metadata.split(" ")
            if mode not in {"100644", "100755"} or kind != "blob":
                raise CustomizationServiceError("invalid_staged_paths", 422)
            entries[path] = oid
        if sorted(entries) != receipt["package_files"]:
            raise CustomizationServiceError("invalid_staged_paths", 422)
        base_entries = {}
        for entry in _git(
            bare, "ls-tree", "-r", "-z", change.base_commit, "--", package_path,
        ).split("\0"):
            if entry:
                metadata, _, path = entry.partition("\t")
                base_entries[path] = metadata.split(" ")[0]
        if any(path not in entries and base_entries.get(path) not in {"100644", "100755"}
               for path in changed):
            raise CustomizationServiceError("invalid_staged_paths", 422)
        if hashlib.sha256(_git_blob(bare, f"{change.base_commit}:registry.json")).hexdigest() != receipt["catalog_digest"]:
            raise CustomizationServiceError("catalog_digest_mismatch", 409)
        name = package_path.split("/")[1]
        if change.target_tool_name and name != change.target_tool_name:
            raise CustomizationServiceError("branch_target_mismatch", 422)
        manifest_path = package_path + "/tool.json"
        revision_base = change.base_commit
        if change.target_tool_name:
            if change.tool_target == "revit" and base_entries:
                raise CustomizationServiceError("branch_tool_exists", 409)
            if manifest_path not in base_entries:
                revision_base = self._published_branch_seed(change, bare, package_path)
        elif base_entries:
            raise CustomizationServiceError("branch_tool_exists", 409)
        files = {path[len(package_path) + 1:]: _git_blob(bare, oid) for path, oid in entries.items()}
        checked = (check_branch_package(files, name, target=change.tool_target) if change.tool_target in ("archicad", "revit")
                   else check_branch_package(files, name))
        if (change.target_tool_name and checked.manifest is not None
                and isinstance(checked.manifest.get("name"), str)
                and checked.manifest["name"] != change.target_tool_name):
            raise CustomizationServiceError("branch_target_mismatch", 422)
        if not checked.ok:
            raise CustomizationServiceError("branch_package_invalid", 422, failures=checked.failures)
        if change.target_tool_name:
            try:
                try:
                    base_manifest = json.loads(_git_blob(bare, f"{revision_base}:{manifest_path}"))
                except CustomizationServiceError as exc:
                    if revision_base == change.base_commit:
                        raise
                    raise CustomizationServiceError("branch_revise_target_missing", 404) from exc
                if revision_base != change.base_commit and (
                    not isinstance(base_manifest, dict) or base_manifest.get("entry") != "main.csx"
                    or not isinstance(base_manifest.get("provenance"), dict)
                    or base_manifest["provenance"].get("author") != "agent"
                ):
                    raise CustomizationServiceError("branch_revise_target_missing", 404)
                if (change.tool_target == "revit" and
                        checked.manifest["provenance"]["created"] != base_manifest["provenance"]["created"]):
                    raise CustomizationServiceError("branch_target_mismatch", 422)
                base_version = _BRANCH_VERSION.fullmatch(base_manifest["version"])
                staged_version = _BRANCH_VERSION.fullmatch(checked.manifest["version"])
                if (not base_version or not staged_version
                        or tuple(map(int, staged_version.groups())) <= tuple(map(int, base_version.groups()))):
                    raise ValueError("version must increase")
            except (ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
                raise CustomizationServiceError("branch_version_not_greater", 409) from exc
        return changed, files

    @staticmethod
    def _verify_raw_graph_declarations(
        change: ChangeSet, base: Mapping[str, Any], rows: Mapping[str, Any],
        bindings: Mapping[str, Any],
    ) -> None:
        for name, row in rows.items():
            old = base.get(name, {})
            if "graph_input" in row and (
                "graph_input" not in old or row["graph_input"] != old["graph_input"]
            ):
                inherited = bindings.get(name, {}).get("graph_input")
                is_target = (name not in base if change.change_kind == "create"
                             else name == change.target_tool_name)
                requested = change.request_graph_input if is_target else None
                authorized = requested if requested is not None else inherited
                if (authorized is None or type(row["graph_input"]) is not str
                        or row["graph_input"] != authorized):
                    raise CustomizationServiceError("graph_input_unreserved", 422)

    @staticmethod
    def _verify_stage_policy(
        change: ChangeSet, body: Mapping[str, Any] | None = None,
        *, removal_target: str | None = None,
        graph_bindings: Mapping[str, Any] | None = None,
    ) -> tuple[str, ...]:
        """Validate every changed path and the trusted derived registry update.

        Returns the validated changed paths. Validation semantics are unchanged:
        every refusal below still raises exactly as before.
        """
        bare = _bare_repo(change.tenant_id)
        changed_raw = _git(
            bare, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z",
            change.base_commit, change.staged_commit or "",
        )
        changed = [path for path in changed_raw.split("\0") if path]
        if not changed or "registry.json" not in changed:
            raise CustomizationServiceError("invalid_staged_paths", 422)
        policy = load_policy()
        for path in changed:
            try:
                mutability = classify_path(policy, change.desired_platform_release, path)
            except PlatformReleasePolicyError as exc:
                raise CustomizationServiceError("invalid_staged_paths", 422) from exc
            if mutability == "frozen" and path != "registry.json":
                raise CustomizationServiceError("frozen_path_changed", 403)
            if mutability not in {"slushy", "tenant_owned", "frozen"}:
                raise CustomizationServiceError("unclassified_path_changed", 403)
        tree = _git(bare, "ls-tree", "-r", "-z", change.staged_commit or "")
        for entry in (item for item in tree.split("\0") if item):
            metadata, _, path = entry.partition("\t")
            mode = metadata.split(" ", 1)[0]
            if path in changed and mode not in {"100644", "100755"}:
                code = (
                    "staged_symlink_denied"
                    if mode == "120000"
                    else "staged_file_mode_denied"
                )
                raise CustomizationServiceError(code, 403)
        registry_raw = _git_blob(
            bare, f"{change.staged_commit}:registry.json"
        ).decode("utf-8")
        base_registry_raw = _git_blob(
            bare, f"{change.base_commit}:registry.json"
        ).decode("utf-8")
        try:
            registry = json.loads(registry_raw)
            base_registry = json.loads(base_registry_raw)
        except json.JSONDecodeError as exc:
            raise CustomizationServiceError("invalid_staged_catalog", 422) from exc
        tools = registry.get("tools") if isinstance(registry, dict) else None
        base_tools = base_registry.get("tools") if isinstance(base_registry, dict) else None
        if not isinstance(tools, list) or not isinstance(base_tools, list):
            raise CustomizationServiceError("invalid_staged_catalog", 422)
        base_by_name = {
            item.get("name"): item for item in base_tools
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
        staged_by_name = {
            item.get("name"): item for item in tools
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
        if len(base_by_name) != len(base_tools) or len(staged_by_name) != len(tools):
            raise CustomizationServiceError("invalid_staged_catalog", 422)
        CustomizationService._verify_raw_graph_declarations(
            change, base_by_name, staged_by_name, graph_bindings or {}
        )
        added = [item for name, item in staged_by_name.items() if name not in base_by_name]
        removed = [name for name in base_by_name if name not in staged_by_name]
        modified = [
            name for name, item in base_by_name.items()
            if name in staged_by_name and staged_by_name[name] != item
        ]
        if removal_target is not None:
            if change.target_tool_name != removal_target:
                raise CustomizationServiceError("invalid_staged_catalog_delta", 422)
            if set(changed) != {"registry.json"}:
                raise CustomizationServiceError("invalid_staged_paths", 422)
            if (
                added or modified or removed != [removal_target]
                or [item for item in base_tools if item.get("name") != removal_target]
                != tools
            ):
                raise CustomizationServiceError("invalid_staged_catalog_delta", 422)
            if sum(item.get("name") == removal_target for item in base_tools) != 1:
                raise CustomizationServiceError("invalid_staged_catalog_delta", 422)
            if body is not None and set(body) - {"receipt"}:
                raise CustomizationServiceError("invalid_staged_tool", 422)
            return tuple(changed)
        if change.change_kind == "create":
            if modified:
                raise CustomizationServiceError("existing_catalog_entry_changed", 403)
            if len(added) != 1 or removed:
                raise CustomizationServiceError("invalid_staged_catalog_delta", 422)
            staged_tool = added[0]
        elif change.change_kind == "revise":
            target = change.target_tool_name
            if added or removed or modified != [target]:
                raise CustomizationServiceError("invalid_staged_catalog_delta", 422)
            base_tool = base_by_name.get(target)
            staged_tool = staged_by_name.get(target)
            if not isinstance(base_tool, dict) or not isinstance(staged_tool, dict):
                raise CustomizationServiceError("invalid_staged_catalog_delta", 422)
            for key in ("name", "entry", "kind", "engine_op", "capabilities"):
                if staged_tool.get(key) != base_tool.get(key):
                    raise CustomizationServiceError("invalid_staged_catalog_revision", 422)
            schema_changes = [
                _revision_schema_change(base_tool.get(key), staged_tool.get(key))
                for key in ("params", "returns")
            ]
            if "breaking" in schema_changes:
                raise CustomizationServiceError("invalid_staged_catalog_revision", 422)
            base_version = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", str(base_tool.get("version", "")))
            staged_version = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", str(staged_tool.get("version", "")))
            if not base_version or not staged_version:
                raise CustomizationServiceError("invalid_staged_catalog_revision", 422)
            if "additive" in schema_changes:
                if (staged_version.group(1) != base_version.group(1)
                        or staged_version.group(2) != str(int(base_version.group(2)) + 1)
                        or staged_version.group(3) != "0"):
                    raise CustomizationServiceError("invalid_staged_catalog_revision", 422)
            elif (staged_version.groups()[:2] != base_version.groups()[:2]
                    or int(staged_version.group(3)) != int(base_version.group(3)) + 1):
                raise CustomizationServiceError("invalid_staged_catalog_revision", 422)
            entry_path = base_tool.get("entry")
            if not isinstance(entry_path, str):
                raise CustomizationServiceError("invalid_staged_tool_entry", 422)
            allowed = {
                "registry.json", entry_path,
                f"tools/{target}/tool.json",
            }
            if set(changed) != allowed:
                raise CustomizationServiceError("invalid_staged_paths", 422)
        else:
            raise CustomizationServiceError("invalid_staged_catalog_delta", 422)
        _, create_name = _stage_request_details(change)
        expected_name = _stage_tool_name(change, create_name)
        if expected_name is not None and staged_tool.get("name") != expected_name:
            raise CustomizationServiceError("plan_binding_mismatch", 422)
        entry = staged_tool.get("entry")
        if (not isinstance(entry, str) or not entry.startswith("tools/")
                or entry not in changed):
            raise CustomizationServiceError("invalid_staged_tool_entry", 422)
        if body is not None:
            tool = body.get("tool")
            if not isinstance(tool, Mapping) or dict(tool) != staged_tool:
                raise CustomizationServiceError("invalid_staged_tool", 422)
        return tuple(changed)

    def confirm(self, *, tenant_id: str, change_set_id: str) -> dict[str, Any]:
        tenant_id = _tenant_id(tenant_id)
        if not deps.auth_live():
            raise CustomizationServiceError("customization_auth_required", 503)
        if not enabled(6, tenant_id):
            raise CustomizationServiceError("customization_publish_disabled", 404)
        try:
            change = self.store.get_change_set(
                tenant_id=tenant_id, change_set_id=change_set_id
            )
        except ChangeSetNotFoundError as exc:
            raise CustomizationServiceError("confirmation_not_available", 404) from exc
        _require_publishable_target(change)
        if change.state is not ChangeState.STAGED or not change.staged_commit or not change.catalog_digest:
            raise CustomizationServiceError("confirmation_not_available")
        staff = os.environ.get("LEAF_CUSTOMIZATION_INTERNAL_APPROVER_SUBJECT", "").strip()
        if not staff:
            raise CustomizationServiceError("staff_authority_unavailable", 503)
        confirmation = self._authority().issue_publish_confirmation(
            staged_change=StagedChange(tenant_id, change.change_set_id, change.staged_commit, change.catalog_digest,
                                        change.desired_platform_release, change.workspace_contract_digest,
                                        change.author_subject, True),
            author_binding=TenantBinding(tenant_id, change.author_subject, "owner", True),
            staff_authority=StaffAuthority(staff, True, True),
        )
        return {"confirmation_id": confirmation.confirmation_id}

    def pending_confirmation(
        self, *, tenant: Any, receipt: Mapping[str, Any]
    ) -> dict[str, Any]:
        tenant_id = _tenant_id(tenant)
        if not enabled(6, tenant_id):
            raise CustomizationServiceError("customization_publish_disabled", 404)
        binding = _binding(tenant)
        change_id = receipt.get("change_set_id")
        if not isinstance(change_id, str):
            raise CustomizationServiceError("invalid_staged_receipt", 422)
        change = self.store.get_change_set(
            tenant_id=tenant_id, change_set_id=change_id
        )
        _require_publishable_target(change)
        validated = self._validate_receipt(receipt, change)
        if self._raw_receipt(change) != dict(validated):
            raise CustomizationServiceError("staged_receipt_mismatch")
        if binding.subject != change.author_subject and binding.role != "owner":
            raise CustomizationServiceError("tenant_role_denied", 403)
        record = self.store.find_unconsumed_confirmation(
            tenant_id=tenant_id, change_set_id=change_id
        )
        if record is None:
            raise CustomizationServiceError("independent_approval_pending", 409)
        return {"confirmation_id": record["confirmation_id"]}

    def _superseded_reason(self, change: ChangeSet) -> str | None:
        """The server reason code that ended this publish, or None when unreadable.

        Read only for a terminal SUPERSEDED row, so the polling path pays nothing.
        Codes are server constants (for example branch_branch_version_conflict).
        """
        try:
            events = self.store.audit_events(tenant_id=change.tenant_id, change_set_id=change.change_set_id)
        except Exception as exc:
            _LOG.warning("superseded_reason_unavailable: change_set=%s exception=%s",
                         change.change_set_id, type(exc).__name__)
            return None
        for event in reversed(events):
            if event.next_state is ChangeState.SUPERSEDED:
                reason = event.reason_code
                return reason if isinstance(reason, str) and re.fullmatch(r"[a-z0-9_]{1,200}", reason) else None
        return None

    @staticmethod
    def _publication_status(change: ChangeSet, status: str) -> dict[str, Any]:
        """Return the bounded agent-facing view, without approval material."""
        result: dict[str, Any] = {
            "contract": CONTRACT,
            "change_set_id": change.change_set_id,
            "status": status,
        }
        if change.tool_target in _CAD_PACKAGE_ROOTS:
            result["target"] = change.tool_target
            if change.staged_commit:
                manifest = CustomizationService._staged_tool(change)
                result.update(name=manifest["name"], version=manifest["version"])
            elif change.target_tool_name:
                result["name"] = change.target_tool_name
        elif status == "published":
            result["catalog_digest"] = change.catalog_digest
        return result

    def _review_target(
        self, viewer: TenantBinding, change_set_id: str, *, allow_author_view: bool = False,
    ) -> tuple[ChangeSet, dict | None, dict | None]:
        reviewer = viewer.role in {"owner", "reviewer"}
        if not reviewer and not allow_author_view:
            raise CustomizationServiceError("approver_role_denied", 403)
        key = {"tenant_id": viewer.tenant_id, "change_set_id": change_set_id}
        try:
            change = self.store.get_change_set(**key)
        except ChangeSetNotFoundError as exc:
            if not reviewer:
                raise CustomizationServiceError("approver_role_denied", 403) from exc
            raise CustomizationServiceError("review_target_stale", 409) from exc
        if not reviewer and viewer.subject != change.author_subject:
            raise CustomizationServiceError("approver_role_denied", 403)
        review = None
        if change.staged_commit:
            review = self.store.get_review_decision(**key, staged_commit=change.staged_commit)
        return change, review, self.store.get_publication_request(**key)

    def _review_eligibility(
        self, viewer: TenantBinding, change: ChangeSet, review: dict | None, request: dict | None, *,
        gate_open: bool, staged_commit: str | None, catalog_digest: str | None, decision: str | None = None,
    ) -> str:
        """Return the viewer's approval kind, or the reason this review is unavailable."""
        if not gate_open or not customization_flags.inline_review_enabled(viewer.tenant_id):
            raise CustomizationServiceError("inline_review_disabled", 404)
        if viewer.role not in {"owner", "reviewer"}:
            raise CustomizationServiceError("approver_role_denied", 403)
        if not staged_commit or not catalog_digest or (staged_commit, catalog_digest) != (
            change.staged_commit, change.catalog_digest
        ):
            raise CustomizationServiceError("review_target_stale", 409)
        if review is not None:
            raise CustomizationServiceError("review_already_decided", 409)
        if change.state is not ChangeState.STAGED and not (
            decision == "approve" and change.state is ChangeState.PUBLISHED
        ):
            raise CustomizationServiceError("review_target_stale", 409)
        if request and request["status"] == "denied" and not (
            decision == "request_changes" and request["reason_code"] == "reviewer_requested_changes"
        ):
            raise CustomizationServiceError("review_target_stale", 409)
        is_self = viewer.subject == change.author_subject
        if is_self and not customization_flags.self_approval_allowed(viewer.tenant_id):
            raise CustomizationServiceError("self_approval_not_allowed", 403)
        if change.state is ChangeState.STAGED and decision != "request_changes":
            if not self._publication_policy_state(viewer.tenant_id)[0]:
                raise CustomizationServiceError("tool_publication_disabled", 409)
        return "self" if is_self else "independent"

    def review_context(self, *, tenant: Any, change_set_id: str, gate_open: bool) -> dict[str, Any]:
        viewer = _binding(tenant)
        change, review, request = self._review_target(viewer, change_set_id, allow_author_view=True)
        refusal_reason_code = None
        try:
            _require_publishable_target(change)
            kind = self._review_eligibility(
                viewer, change, review, request, gate_open=gate_open,
                staged_commit=change.staged_commit, catalog_digest=change.catalog_digest,
            )
        except CustomizationServiceError as exc:
            kind = None
            refusal_reason_code = exc.code

        # Refresh can finish bookkeeping for a committed publication. It has
        # no authority to start or resume the external publish.
        if gate_open and change.state is ChangeState.PUBLISHED and review is None:
            fields = self._published_review_fields(change, request)
            if fields is not None:
                try:
                    review = self._record_review(change, "approve", fields)
                except IdempotencyReplayError:
                    review = self.store.get_review_decision(
                        tenant_id=viewer.tenant_id, change_set_id=change_set_id, staged_commit=change.staged_commit,
                    )
        return {
            "viewer_may_approve": kind is not None,
            "approval_kind_if_approved": kind,
            "refusal_reason_code": refusal_reason_code,
            "review": None if review is None else {
                key: review[key] for key in ("decision", "approval_kind", "approver_role", "decided_at")
            },
            "flags": {
                "plan_mode": customization_flags.plan_mode_enabled(viewer.tenant_id),
                "inline_review": customization_flags.inline_review_enabled(viewer.tenant_id),
                "self_approval": bool(customization_flags.self_approval_allowed(viewer.tenant_id)
                                      and viewer.role in {"owner", "reviewer"}),
            },
        }

    def _published_review_fields(self, change: ChangeSet, request: dict | None) -> dict | None:
        if not request or not request["confirmation_id"]:
            return None
        confirmation_id = request["confirmation_id"]
        record = self.store.get_confirmation(confirmation_id=confirmation_id)
        if not record or not record["consumed"] or "approval_kind" not in record["payload"]:
            return None
        confirmation, _ = self._authority().verify_publish_confirmation(
            tenant_id=change.tenant_id, confirmation_id=confirmation_id, allow_consumed=True,
            request=PublishRequest(change.change_set_id, change.staged_commit, change.catalog_digest,
                                   change.desired_platform_release, change.workspace_contract_digest),
        )
        if (confirmation.approver_subject != change.approver_subject
                or confirmation.author_subject != change.author_subject
                or confirmation.approver_role not in {"owner", "reviewer"}):
            raise CustomizationServiceError("review_target_stale", 409)
        return {
            "confirmation_id": confirmation_id, "approval_kind": confirmation.approval_kind,
            "approver_subject": confirmation.approver_subject, "approver_role": confirmation.approver_role,
            "comment": json.loads(request["review_details_json"] or "{}").get("comment"),
        }

    def _record_review(self, change: ChangeSet, decision: str, fields: dict) -> dict:
        decided_at = self.store.record_review_decision(
            tenant_id=change.tenant_id, change_set_id=change.change_set_id, staged_commit=change.staged_commit,
            catalog_digest=change.catalog_digest, decision=decision, **fields,
        )
        return {"decision": decision, "approval_kind": fields["approval_kind"],
                "approver_role": fields["approver_role"], "decided_at": decided_at}

    def decide_review(self, *, tenant: Any, change_set_id: str, staged_commit: str, catalog_digest: str,
                      decision: str, comment: str | None) -> dict[str, Any]:
        reviewer = _binding(tenant)
        tenant_id = reviewer.tenant_id
        key = {"tenant_id": tenant_id, "change_set_id": change_set_id}
        change, review, request = self._review_target(reviewer, change_set_id)
        _require_publishable_target(change)
        kind = self._review_eligibility(reviewer, change, review, request, gate_open=True,
                                        staged_commit=staged_commit, catalog_digest=catalog_digest, decision=decision)
        fields = {"approver_subject": reviewer.subject, "approver_role": reviewer.role,
                  "approval_kind": kind, "comment": comment, "confirmation_id": None}
        if change.state is ChangeState.PUBLISHED:
            fields = self._published_review_fields(change, request)
            if fields is None:
                raise CustomizationServiceError("review_target_stale", 409)
        elif decision == "approve":
            confirmation = self._authority().issue_publish_confirmation(
                staged_change=StagedChange(
                    tenant_id, change_set_id, staged_commit, catalog_digest, change.desired_platform_release,
                    change.workspace_contract_digest, change.author_subject, True,
                ),
                author_binding=TenantBinding(tenant_id, change.author_subject, "owner", True),
                approver_binding=reviewer, allow_self_approval=kind == "self", approval_kind=kind,
            )
            fields["confirmation_id"] = confirmation.confirmation_id
            self.store.get_or_create_publication_request(**key)
            request = self.store.bind_publication_confirmation(
                **key, confirmation_id=confirmation.confirmation_id, review_comment=comment,
            )
            if request["status"] == "denied":
                raise CustomizationServiceError("review_target_stale", 409)
            author = deps.TenantContext(tenant_id, subject=change.author_subject)
            try:
                self._continue_publication(author, change, confirmation.confirmation_id)
            except AuthorityError as exc:
                if exc.reason_code == "confirmation_replayed":
                    raise CustomizationServiceError("review_target_stale", 409) from exc
                raise
            except CustomizationServiceError as exc:
                if exc.code == "publish_recovery_authority_invalid":
                    raise CustomizationServiceError("review_target_stale", 409) from exc
                raise
        elif decision == "request_changes":
            self.store.get_or_create_publication_request(**key)
            request = self.store.deny_publication_request(**key, reason_code="reviewer_requested_changes",
                                                          review_details=fields)
            if request["reason_code"] != "reviewer_requested_changes":
                raise CustomizationServiceError("review_target_stale", 409)
            if request["review_details_json"]:
                fields = json.loads(request["review_details_json"])
        else:
            raise CustomizationServiceError("invalid_review_request", 422)

        status = "published" if decision == "approve" else "denied"
        publication = self._publication_status(change, status)
        try:
            recorded = self._record_review(change, decision, fields)
        except IdempotencyReplayError as exc:
            # A card refresh can complete the audit after this POST published.
            # Acknowledge only the receipt issued by this call in that race.
            existing = self.store.get_review_decision(**key, staged_commit=staged_commit)
            if (decision != "approve" or change.state is not ChangeState.STAGED or not existing
                    or existing["confirmation_id"] != fields["confirmation_id"]):
                raise CustomizationServiceError("review_already_decided", 409) from exc
            recorded = {name: existing[name] for name in ("decision", "approval_kind", "approver_role", "decided_at")}
        return {
            **{key: publication[key] for key in ("contract", "change_set_id", "status", "name", "version")
               if key in publication},
            **recorded,
        }

    def request_publication(
        self, *, tenant: Any, change_set_id: str
    ) -> dict[str, Any]:
        """Continue publication from durable data under the account policy."""
        tenant_id = _tenant_id(tenant)
        if not deps.auth_live():
            raise CustomizationServiceError("customization_auth_required", 503)
        if not enabled(6, tenant_id):
            raise CustomizationServiceError("customization_publish_disabled", 404)

        # JWT callers still need a current owner/editor binding. A subject-less
        # TenantContext is produced only by require_tenant's exact dispatch
        # back-edge allowlist, whose authority can request continuation but can
        # neither issue nor supply the independent confirmation.
        if getattr(tenant, "subject", None) is not None:
            binding = _binding(tenant)
            if binding.role not in {"owner", "editor"}:
                raise CustomizationServiceError("tenant_role_denied", 403)

        try:
            change = self.store.get_change_set(
                tenant_id=tenant_id, change_set_id=change_set_id
            )
            _require_publishable_target(change)
            if change.state is ChangeState.STAGING:
                return self._publication_status(change, "staging")
            continuation = self.store.get_or_create_publication_request(
                tenant_id=tenant_id, change_set_id=change.change_set_id
            )
        except ChangeSetNotFoundError as exc:
            raise CustomizationServiceError(
                "publication_request_not_available", 404
            ) from exc

        if change.state is ChangeState.PUBLISHED:
            if change.tool_target in _CAD_PACKAGE_ROOTS:
                self._published_branch_result(change)
                return self._publication_status(change, "published")
            try:
                effective = self.store.get_effective_catalog(tenant_id=tenant_id)
            except ChangeSetNotFoundError as exc:
                raise CustomizationServiceError("publish_not_available") from exc
            if effective.change_set_id != change.change_set_id:
                raise CustomizationServiceError("publish_not_available")
            return self._publication_status(change, "published")

        if change.state is ChangeState.SUPERSEDED:
            raise CustomizationServiceError("publish_superseded", 409)
        if change.state not in {ChangeState.STAGED, ChangeState.PUBLISHING}:
            raise CustomizationServiceError("publication_request_not_available")
        if change.tool_target in _CAD_PACKAGE_ROOTS and not customization_flags.plugin_builder_enabled(tenant_id):
            if change.tool_target != "branch":
                raise CustomizationServiceError("tenant_catalog_unavailable", 503)
            self._branch_dev_root(tenant_id)

        # Denial is terminal for the durable request regardless of later
        # account-policy changes. It is resolved before policy or receipt
        # lookup so no subsequent authority can revive the denied work.
        if (change.state is ChangeState.STAGED
                and continuation.get("status") == "denied"):
            return self._publication_status(change, "denied")

        publication_enabled, approval_required = self._publication_policy_state(
            tenant_id
        )
        if change.tool_target in _CAD_PACKAGE_ROOTS:
            # Branch entries always need a human review.
            approval_required = True
        if not publication_enabled:
            raise CustomizationServiceError("tool_publication_disabled", 409)

        confirmation_id = continuation.get("confirmation_id")
        if change.state is ChangeState.STAGED:
            record = self.store.find_unconsumed_confirmation(
                tenant_id=tenant_id, change_set_id=change.change_set_id
            )
            if (approval_required and record is not None
                    and self._is_automatic_publication_confirmation(record)):
                record = None
            if (record is None
                    and not approval_required):
                record = self._issue_automatic_publication_confirmation(change)
            if record is None:
                return self._publication_status(change, "awaiting_approval")
            if confirmation_id != record["confirmation_id"]:
                continuation = self.store.bind_publication_confirmation(
                    tenant_id=tenant_id,
                    change_set_id=change.change_set_id,
                    confirmation_id=record["confirmation_id"],
                )
                if continuation["status"] == "denied":
                    return self._publication_status(change, "denied")
                confirmation_id = continuation["confirmation_id"]
        elif confirmation_id is None:
            raise CustomizationServiceError(
                "publish_recovery_authority_invalid", 403
            )
        else:
            bound = self.store.get_confirmation(confirmation_id=confirmation_id)
            if bound and bound["payload"].get("approval_kind") is not None:
                tenant = deps.TenantContext(tenant_id, subject=change.author_subject)

        return self._continue_publication(tenant, change, confirmation_id)

    def _continue_publication(self, tenant: Any, change: ChangeSet, confirmation_id: str) -> dict[str, Any]:
        tenant_id = change.tenant_id
        request = PublishRequest(
            change.change_set_id,
            change.staged_commit or "",
            change.catalog_digest or "",
            change.desired_platform_release,
            change.workspace_contract_digest,
        )
        key_material = json.dumps(
            {"tenant_id": tenant_id, "change_set_id": change.change_set_id},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        idempotency_key = (
            "publication-request:"
            + hashlib.sha256(key_material).hexdigest()
        )
        self._publish(
            tenant=tenant,
            request=request,
            confirmation_id=confirmation_id,
            idempotency_key=idempotency_key,
            require_actor_binding=False,
        )
        durable = self.store.get_change_set(
            tenant_id=tenant_id, change_set_id=change.change_set_id
        )
        if durable.state is not ChangeState.PUBLISHED:
            raise CustomizationServiceError("customization_publish_incomplete", 503)
        return self._publication_status(durable, "published")

    @staticmethod
    def _publication_policy_state(tenant_id: str) -> tuple[bool, bool]:
        """Read the account's tighten-only publication policy.

        Missing state means approval is off. An unavailable or invalid policy
        authority requires approval, so an outage can never auto-publish.
        """
        try:
            state = agent_policy.load_tenant_state(tenant_id)
            action = agent_policy.effective_action(
                agent_policy.load_policy(),
                "request_publication",
                tenant_overlay=state["overlay"],
            )
        except Exception:  # noqa: BLE001 - policy authority outages fail closed
            return True, True
        if action is None:
            return True, True
        return action.enabled, action.policy != "auto"

    @staticmethod
    def _is_automatic_publication_confirmation(record: Mapping[str, Any]) -> bool:
        payload = record.get("payload")
        return (
            isinstance(payload, Mapping)
            and payload.get("approver_subject")
            == "leaf:server:auto-publication-policy"
        )

    def _issue_automatic_publication_confirmation(
        self, change: ChangeSet
    ) -> dict[str, Any]:
        """Mint the same exact, signed, one-use receipt as manual approval.

        The fixed subject is server-owned and distinct from every Auth0 author.
        It grants no reusable authority and appears in the durable publication
        audit as the approver subject.
        """
        confirmation = self._authority().issue_publish_confirmation(
            staged_change=StagedChange(
                change.tenant_id,
                change.change_set_id,
                change.staged_commit or "",
                change.catalog_digest or "",
                change.desired_platform_release,
                change.workspace_contract_digest,
                change.author_subject,
                True,
            ),
            author_binding=TenantBinding(
                change.tenant_id, change.author_subject, "owner", True
            ),
            staff_authority=StaffAuthority(
                "leaf:server:auto-publication-policy", True, True
            ),
        )
        return {"confirmation_id": confirmation.confirmation_id}

    def deny_publication(
        self, *, tenant_id: str, change_set_id: str
    ) -> dict[str, Any]:
        """Record an independent trusted denial without issuing authority."""
        tenant_id = _tenant_id(tenant_id)
        if not deps.auth_live():
            raise CustomizationServiceError("customization_auth_required", 503)
        if not enabled(6, tenant_id):
            raise CustomizationServiceError("customization_publish_disabled", 404)
        change = self.store.get_change_set(
            tenant_id=tenant_id, change_set_id=change_set_id
        )
        _require_publishable_target(change)
        if change.state is not ChangeState.STAGED:
            raise CustomizationServiceError("publication_denial_not_available")
        staff = os.environ.get(
            "LEAF_CUSTOMIZATION_INTERNAL_APPROVER_SUBJECT", ""
        ).strip()
        if not staff:
            raise CustomizationServiceError("staff_authority_unavailable", 503)
        self.store.get_or_create_publication_request(
            tenant_id=tenant_id,
            change_set_id=change.change_set_id,
        )
        try:
            self.store.deny_publication_request(
                tenant_id=tenant_id,
                change_set_id=change.change_set_id,
                reason_code="independent_approver_denied",
            )
        except ChangeSetConflictError as exc:
            raise CustomizationServiceError("publication_denial_not_available") from exc
        return self._publication_status(change, "denied")

    def publish(self, *, tenant: Any, request: PublishRequest, confirmation_id: str, idempotency_key: str) -> dict[str, Any]:
        return self._publish(
            tenant=tenant,
            request=request,
            confirmation_id=confirmation_id,
            idempotency_key=idempotency_key,
            require_actor_binding=True,
        )

    def _publish(
        self, *, tenant: Any, request: PublishRequest, confirmation_id: str,
        idempotency_key: str, require_actor_binding: bool,
    ) -> dict[str, Any]:
        tenant_id = _tenant_id(tenant)
        if not enabled(6, tenant_id):
            raise CustomizationServiceError("customization_publish_disabled", 404)
        if require_actor_binding:
            binding = _binding(tenant)
            if binding.role not in {"owner", "editor"}:
                raise CustomizationServiceError("tenant_role_denied", 403)
        change = self._record_fields_change(tenant_id, request.change_set_id)
        _require_publishable_target(change)
        if (change.staged_commit, change.catalog_digest, change.desired_platform_release, change.workspace_contract_digest) != (
            request.staged_commit, request.catalog_digest, request.platform_release, request.workspace_contract_digest):
            raise CustomizationServiceError("staged_receipt_mismatch")
        if change.state not in {ChangeState.STAGED, ChangeState.PUBLISHING, ChangeState.PUBLISHED}:
            raise CustomizationServiceError("publish_not_available")
        if change.tool_target in _CAD_PACKAGE_ROOTS and not customization_flags.plugin_builder_enabled(tenant_id):
            if change.tool_target != "branch":
                raise CustomizationServiceError("tenant_catalog_unavailable", 503)
            self._branch_dev_root(tenant_id)
        self._verify_catalog(tenant_id, request.staged_commit, request.catalog_digest)
        self._verified_record_fields(change, set())
        if change.state is ChangeState.PUBLISHED:
            if change.tool_target in _CAD_PACKAGE_ROOTS:
                return self._published_branch_result(change)
            effective = self._record_fields_pin(tenant_id)
            if self._pin_is_change(effective, change):
                return {"contract": CONTRACT, "tenant_id": effective.tenant_id,
                        "change_set_id": effective.change_set_id, "catalog_commit": effective.catalog_commit,
                        "catalog_digest": effective.catalog_digest,
                        "platform_release": effective.effective_platform_release,
                        "workspace_contract_digest": effective.workspace_contract_digest}
            raise CustomizationServiceError("publish_not_available")
        if change.tool_target not in _CAD_PACKAGE_ROOTS:
            self._verify_record_fields_predecessor(change)
        # The later catalog a create is replayed onto when one was published after it.
        rebase_onto: str | None = None
        if change.state is ChangeState.PUBLISHING:
            try:
                confirmation, signature = (
                    self._authority().verify_publish_confirmation(
                        tenant_id=tenant_id,
                        request=request,
                        confirmation_id=confirmation_id,
                        allow_consumed=True,
                    )
                )
            except AuthorityError as exc:
                raise CustomizationServiceError(
                    "publish_recovery_authority_invalid", 403
                ) from exc
            if confirmation.approver_subject != change.approver_subject:
                raise CustomizationServiceError("publish_recovery_authority_invalid", 403)
            if change.tool_target not in _CAD_PACKAGE_ROOTS:
                # Strict: a transient store or git failure here must stay a
                # retryable 503. Falling back to the base would turn a replay that
                # already landed into publish_conflict and supersede it.
                rebase_onto = self._addition_rebase_target(change, strict=True)
        else:
            confirmation, signature = self._authority().verify_publish_confirmation(
                tenant_id=tenant_id,
                request=request,
                confirmation_id=confirmation_id,
            )
            # Before prepare_publish: a stale addition must leave the change
            # STAGED and its confirmation unconsumed.
            if change.tool_target not in _CAD_PACKAGE_ROOTS:
                rebase_onto = self._refuse_stale_addition_base(change)
        if (change.tool_target in _CAD_PACKAGE_ROOTS
                and confirmation.approver_subject == "leaf:server:auto-publication-policy"):
            raise CustomizationServiceError("independent_approval_pending", 409)
        if confirmation.approval_kind is not None and require_actor_binding:
            raise CustomizationServiceError("inline_review_required", 403)
        if (change.tool_target == "revit" and change.target_tool_name
                and change.state is not ChangeState.PUBLISHING):
            self._published_branch_seed(change, _bare_repo(tenant_id), f"revit-tools/{change.target_tool_name}")
        publishing = self.store.prepare_publish(
            tenant_id=tenant_id,
            change_set_id=change.change_set_id,
            confirmation_id=confirmation_id,
            confirmation_signature=signature,
            approver_subject=confirmation.approver_subject,
            idempotency_key=idempotency_key,
            require_bound_confirmation=not require_actor_binding,
        )
        if change.tool_target in _CAD_PACKAGE_ROOTS:
            try:
                files, name = self._branch_package_files(change)
                review = None
                if confirmation.approval_kind and confirmation.approver_role:
                    review = {"approval": confirmation.approval_kind, "approver_role": confirmation.approver_role}
                if customization_flags.plugin_builder_enabled(tenant_id):
                    try:
                        result = tenant_publish.publish_tenant_tool(
                            files, name, tenant_id, online_signer.configured_signer(),
                            os.environ["LEAF_TENANT_TOOLS_DIR"], datetime.now(timezone.utc),
                            target=change.tool_target)
                    except online_signer.SignerUnavailable as exc:
                        raise tenant_publish.TenantPublishError("signer_unavailable") from exc
                    except tenant_catalog.TenantCatalogError as exc:
                        raise tenant_publish.TenantPublishError("tenant_catalog_unavailable") from exc
                else:
                    result = publish_branch_package(files, name, self._branch_dev_root(tenant_id), review=review)
            except (DevPublishError, tenant_publish.TenantPublishError) as exc:
                if (exc.code not in {"signer_unavailable", "tenant_catalog_unavailable"}
                        and (confirmation.approval_kind is None or exc.code != "branch_dev_catalog_unavailable")):
                    self.store.supersede_publish(
                        tenant_id=tenant_id, change_set_id=change.change_set_id,
                        expected_version=publishing.version,
                        idempotency_key=idempotency_key, reason_code="branch_" + exc.code,
                    )
                    _LOG.warning(
                        "customization_publish_superseded: change_set=%s code=%s",
                        change.change_set_id, exc.code,
                    )
                raise CustomizationServiceError(
                    exc.code, exc.status_code if isinstance(exc, tenant_publish.TenantPublishError) else (
                        409 if exc.code == "branch_version_conflict" else (
                        422 if exc.code == "branch_package_invalid" else 503
                    )), failures=exc.failures,
                ) from exc
            except OSError as exc:
                code = ("tenant_catalog_unavailable" if customization_flags.plugin_builder_enabled(tenant_id)
                        else "branch_dev_catalog_unavailable")
                raise CustomizationServiceError(code, 503) from exc
            try:
                if change.tool_target == "branch":
                    self.store.publish_branch(
                        tenant_id=tenant_id, change_set_id=change.change_set_id,
                        expected_version=publishing.version, idempotency_key=idempotency_key,
                        approver_subject=confirmation.approver_subject,
                    )
                else:
                    # The store's publish_branch admits only Branch rows, so every other
                    # CAD target finishes through the same audited PUBLISHING -> PUBLISHED
                    # CAS, after the same prepared-approval preconditions publish_branch checks.
                    if (not publishing.staged_commit or not publishing.catalog_digest
                            or publishing.approver_subject != confirmation.approver_subject):
                        raise CustomizationServiceError("publish_not_available")
                    self.store.transition(
                        tenant_id=tenant_id, change_set_id=change.change_set_id,
                        next_state=ChangeState.PUBLISHED, expected_version=publishing.version,
                        idempotency_key=idempotency_key, expected_state=ChangeState.PUBLISHING,
                        approver_subject=confirmation.approver_subject,
                    )
            except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
                raise CustomizationServiceError("record_fields_write_failed", 503) from exc
            return self._branch_publish_result(change, result)
        self.store.verify_removal_predecessor(
            tenant_id=tenant_id, change_set_id=change.change_set_id
        )
        try:
            published_commit = self._harness_publish(change, expected_main_sha=rebase_onto)
        except CustomizationServiceError as exc:
            if exc.status_code == 409 and (exc.code in _HARNESS_PUBLISH_LOST or exc.code == "stale_base"):
                # A lost publish never wins on retry, so leaving it PUBLISHING
                # would hold the tenant's only publish slot forever. End it here.
                self.store.supersede_publish(
                    tenant_id=tenant_id, change_set_id=change.change_set_id,
                    expected_version=publishing.version,
                    idempotency_key=idempotency_key,
                    reason_code=f"harness_{exc.code}",
                )
                _LOG.warning(
                    "customization_publish_superseded: change_set=%s code=%s",
                    change.change_set_id, exc.code,
                )
            raise
        if rebase_onto is not None:
            # Only a verified replay of this staged addition onto rebase_onto may
            # differ from the staged commit (_publish_rebased checks it).
            effective = self._publish_rebased(
                change=change, onto=rebase_onto, commit=published_commit,
                expected_version=publishing.version, idempotency_key=idempotency_key,
                approver_subject=confirmation.approver_subject,
            )
            return {"contract": CONTRACT, "tenant_id": effective.tenant_id,
                    "change_set_id": effective.change_set_id,
                    "catalog_commit": effective.catalog_commit, "catalog_digest": effective.catalog_digest,
                    "platform_release": effective.effective_platform_release,
                    "workspace_contract_digest": effective.workspace_contract_digest}
        if published_commit != request.staged_commit:
            raise CustomizationServiceError("published_commit_mismatch", 502)
        try:
            effective = self.store.publish(tenant_id=tenant_id, change_set_id=change.change_set_id,
                expected_version=publishing.version, idempotency_key=idempotency_key,
                approver_subject=confirmation.approver_subject)
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("record_fields_write_failed", 503) from exc
        return {"contract": CONTRACT, "tenant_id": effective.tenant_id, "change_set_id": effective.change_set_id,
                "catalog_commit": effective.catalog_commit, "catalog_digest": effective.catalog_digest,
                "platform_release": effective.effective_platform_release,
                "workspace_contract_digest": effective.workspace_contract_digest}

    @staticmethod
    def _branch_dev_root(tenant_id: str) -> Path:
        if tenant_id not in customization_flags.internal_tenants():
            raise CustomizationServiceError("branch_publish_internal_only", 403)
        configured = os.environ.get("LEAF_BRANCH_DEV_TOOLS_DIR", "")
        if os.environ.get("LEAF_BRANCH_DEV_TOOLS") != "1" or not configured.strip():
            raise CustomizationServiceError("branch_dev_catalog_unavailable", 503)
        return Path(configured)

    @staticmethod
    def _branch_package_files(change: ChangeSet) -> tuple[dict[str, bytes], str]:
        template_pkg = CustomizationService._template_stage_package(change)
        if template_pkg is not None:
            name, files = template_pkg
            return dict(files), name
        receipt = CustomizationService._branch_receipt_fields(change)
        package = receipt["package_path"]
        bare = _bare_repo(change.tenant_id)
        files = {
            path[len(package) + 1:]: _git_blob(bare, f"{change.staged_commit}:{path}")
            for path in receipt["package_files"]
        }
        return files, package.split("/")[1]

    @staticmethod
    def _branch_publish_result(
        change: ChangeSet, result: DevPublishResult | tenant_publish.TenantPublishResult,
    ) -> dict[str, Any]:
        return {
            "contract": CONTRACT, "tenant_id": change.tenant_id,
            "change_set_id": change.change_set_id, "target": change.tool_target or "branch",
            "name": result.name, "version": result.version,
            "package_digest": result.package_digest,
            **({"catalog": "/api/tool-envelopes/tenant"}
               if customization_flags.plugin_builder_enabled(change.tenant_id)
               else {"dev_catalog": "/api/tool-envelopes/dev"}),
        }

    def _published_branch_result(self, change: ChangeSet) -> dict[str, Any]:
        target = change.tool_target or "branch"
        if customization_flags.plugin_builder_enabled(change.tenant_id):
            files, name = self._branch_package_files(change)
            try:
                _, checked = tenant_publish.reviewed_package(files, name, target=target)
                result = tenant_publish.read_publication(
                    os.environ["LEAF_TENANT_TOOLS_DIR"], change.tenant_id,
                    name, checked.manifest["version"])
                if result.package_digest != checked.package_digest:
                    _, legacy_checked = tenant_publish.reviewed_package(files, name, timeout_cap_ms=None,
                                                                        target=target)
                    if result.package_digest != legacy_checked.package_digest:
                        raise tenant_publish.TenantPublishError("branch_version_conflict", 409)
            except (tenant_publish.TenantPublishError, OSError) as exc:
                raise CustomizationServiceError("publish_not_available", 409) from exc
            return self._branch_publish_result(change, result)
        root = self._branch_dev_root(change.tenant_id)
        files, name = self._branch_package_files(change)
        checked = check_branch_package(files, name)
        if not checked.ok:
            raise CustomizationServiceError("branch_package_invalid", 422, failures=checked.failures)
        try:
            result = read_branch_publication(name, checked.manifest["version"], root)
            if result.package_digest != checked.package_digest:
                raise DevPublishError("branch_version_conflict")
        except (DevPublishError, OSError) as exc:
            raise CustomizationServiceError("publish_not_available", 409) from exc
        return self._branch_publish_result(change, result)

    def _refuse_stale_addition_base(self, change: ChangeSet) -> str | None:
        """Refuse an addition staged on a catalog that is no longer effective.

        Reads only, so the change stays STAGED and its confirmation unconsumed.
        A removal binds and rechecks its own predecessor pin, and a tenant with
        no effective catalog has nothing to be stale against (the harness CAS on
        main still guards that first publish).

        Returns the effective catalog commit when the addition is published by
        replaying it onto that later catalog (see _addition_rebase_target), else
        None. Refuses stale_base for a divergent catalog, a name already listed,
        a path overlap, or an unreadable repository.
        """
        if change.change_kind != "create":
            return None
        try:
            effective = self.store.get_effective_catalog(tenant_id=change.tenant_id)
        except ChangeSetNotFoundError:
            return None
        compatible = hmac.compare_digest(change.base_commit, effective.catalog_commit)
        if not compatible:
            try:
                compatible = _base_descends_by_fixture_backfill(
                    _bare_repo(change.tenant_id), effective.catalog_commit, change.base_commit,
                )
            except (CustomizationServiceError, OSError):
                compatible = False
        if compatible:
            return None
        target = self._addition_rebase_target(change, effective)
        if target is not None:
            return target
        raise CustomizationServiceError(
            "stale_base", 409,
            diagnostic_code="stale_base",
        )

    @staticmethod
    def _has_record_fields_lineage(change: ChangeSet) -> bool:
        return (change.request_graph_input is not None
                or change.base_catalog_change_set_id is not None
                or change.catalog_record_fields_json is not None)

    def _addition_rebase_target(
        self, change: ChangeSet, effective: Any = None, *, strict: bool = False,
    ) -> str | None:
        """The effective catalog commit a create is replayed onto at publish, else None.

        Only a Studio create with no record-field lineage qualifies, onto a pin
        whose own change has none either (a replay carries no graph_input
        bindings) and whose platform release and workspace contract are the
        change's. The effective catalog must descend from the change's base, must
        not list the tool's name, and no commit since the base may touch the
        tool's paths. Reads only; fails closed (None) on an unreadable store or
        repository. With strict (publish recovery), an unreadable store or
        repository raises a retryable 503 instead, so None is a determinate no.
        """
        if (change.change_kind != "create" or change.tool_target in _CAD_PACKAGE_ROOTS
                or not change.staged_commit or self._has_record_fields_lineage(change)):
            return None
        try:
            if effective is None:
                effective = self._record_fields_pin(change.tenant_id)
                if effective is None:
                    return None
            commit = effective.catalog_commit
            if (not isinstance(commit, str) or hmac.compare_digest(change.base_commit, commit)
                    or effective.tenant_id != change.tenant_id
                    or effective.effective_platform_release != change.desired_platform_release
                    or effective.workspace_contract_digest != change.workspace_contract_digest):
                return None
            try:
                pin_change = self.store.get_change_set(
                    tenant_id=change.tenant_id, change_set_id=effective.change_set_id)
            except ChangeSetNotFoundError:
                return None
            except ToolRecordFieldError:
                return None
            except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
                raise CustomizationServiceError("record_fields_read_failed", 503) from exc
            if pin_change.tenant_id != change.tenant_id or self._has_record_fields_lineage(pin_change):
                return None
            bare = _bare_repo(change.tenant_id)
            if _addition_rebase_tool(bare, change.base_commit, change.staged_commit, commit,
                                     strict=strict) is None:
                return None
            return commit
        except CustomizationServiceError:
            if strict:
                raise
            return None
        except OSError as exc:
            if strict:
                raise CustomizationServiceError("tenant_repository_unavailable", 503, cause=exc) from exc
            return None

    def _pin_is_change(self, pin: Any, change: ChangeSet) -> bool:
        """The pin names this change: its staged commit, or its verified replay onto a later catalog."""
        return self._pin_matches_change(pin, change) or self._rebased_pin_matches(pin, change)

    def _rebased_pin_matches(self, pin: Any, change: ChangeSet) -> bool:
        """True when `pin` is this change published by replay onto a later catalog.

        Git objects are immutable, so a positive verification is cached (bounded)
        and catalog resolution pays the git reads once per pin.
        """
        if pin is None or (
            pin.tenant_id, pin.change_set_id, pin.effective_platform_release,
            pin.workspace_contract_digest,
        ) != (
            change.tenant_id, change.change_set_id, change.desired_platform_release,
            change.workspace_contract_digest,
        ) or not change.staged_commit or pin.catalog_commit == change.staged_commit:
            return False
        key = (change.tenant_id, change.change_set_id, change.base_commit, change.staged_commit,
               pin.catalog_commit, pin.catalog_digest)
        with _REBASED_PIN_LOCK:
            if key in _REBASED_PIN_VERIFIED:
                return True
        try:
            # The pin must be the replay this change recorded when it published.
            if self._recorded_published_pin(change) != (pin.catalog_commit, pin.catalog_digest):
                return False
        except CustomizationServiceError:
            return False
        try:
            verified = _rebased_publication_digest(
                _bare_repo(change.tenant_id), change.base_commit, change.staged_commit,
                pin.catalog_commit,
            )
        except (CustomizationServiceError, OSError):
            return False
        if verified is None or not hmac.compare_digest(verified[1], pin.catalog_digest or ""):
            return False
        with _REBASED_PIN_LOCK:
            if len(_REBASED_PIN_VERIFIED) >= _REBASED_PIN_CACHE_MAX:
                _REBASED_PIN_VERIFIED.clear()
            _REBASED_PIN_VERIFIED.add(key)
        return True

    def _recorded_published_pin(self, change: ChangeSet) -> tuple[str, str] | None:
        """The (commit, digest) a rebased publication recorded; None when the staged commit was published."""
        try:
            return self.store.get_published_pin(tenant_id=change.tenant_id, change_set_id=change.change_set_id)
        except ChangeSetConflictError as exc:
            raise CustomizationServiceError("record_fields_invalid", 503) from exc
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc

    def published_catalog(self, change: ChangeSet) -> tuple[str | None, str | None]:
        """(commit, registry digest) a published change put on main.

        Its recorded replay onto a later catalog when it was rebased at publish,
        else its staged commit and catalog digest. Pin checks that compare a pin
        with a change use this rather than the staged commit.
        """
        recorded = self._recorded_published_pin(change)
        return recorded if recorded is not None else (change.staged_commit, change.catalog_digest)

    def _published_catalog(self, target: ChangeSet, current: Any) -> str:
        """The commit a rollback to `target` restores, verified; refuses one it cannot prove.

        A rebased create restores its recorded replay (verified against git: the
        staged addition replayed onto its parent, registry digest equal), so the
        tools published before it stay listed. Without a record the change
        published its staged commit; a live pin on it naming another commit is an
        unrecorded replay and is refused rather than restored to the staged commit.
        """
        recorded = self._recorded_published_pin(target)
        if recorded is None:
            if (current.change_set_id == target.change_set_id
                    and current.catalog_commit != target.staged_commit):
                raise CustomizationServiceError("rollback_target_invalid")
            return target.staged_commit or ""
        commit, digest = recorded
        try:
            verified = _rebased_publication_digest(
                _bare_repo(target.tenant_id), target.base_commit, target.staged_commit or "", commit,
            )
        except OSError as exc:
            raise CustomizationServiceError("tenant_repository_unavailable", 503, cause=exc) from exc
        if verified is None or not hmac.compare_digest(verified[1], digest):
            raise CustomizationServiceError("rollback_target_invalid")
        return commit

    def _publish_rebased(
        self, *, change: ChangeSet, onto: str, commit: str, expected_version: int,
        idempotency_key: str, approver_subject: str,
    ) -> Any:
        """PUBLISHING -> PUBLISHED with the pin on the replayed commit, in one transaction.

        The change row keeps its reviewed staged commit; the effective catalog pin
        names the commit main now holds and its registry digest. Refuses unless the
        commit is exactly the staged addition replayed onto `onto` and `onto` is
        still the effective catalog inside the transaction.
        """
        verified = _rebased_publication_digest(
            _bare_repo(change.tenant_id), change.base_commit, change.staged_commit or "", commit,
        )
        if verified is None or verified[0] != onto:
            raise CustomizationServiceError("published_commit_mismatch", 502)
        digest = verified[1]
        store = self.store
        try:
            with store._transaction() as conn:
                row = store._find_change_set(conn, change.tenant_id, change.change_set_id)
                if (row.change_kind != "create" or row.staged_commit != change.staged_commit
                        or row.base_commit != change.base_commit):
                    raise ChangeSetConflictError("rebased publication no longer matches its change")
                current = store._effective_catalog(conn, change.tenant_id)
                if current.catalog_commit != onto:
                    raise ChangeSetConflictError("effective catalog moved during publication")
                # The PUBLISHED audit records the commit main holds, so rollback and
                # every pin check restore and accept exactly this commit.
                published = store._transition_row(
                    conn, row, ChangeState.PUBLISHED, expected_version, idempotency_key,
                    approver_subject=approver_subject,
                    audit_fields={store.PUBLISHED_COMMIT_KEY: commit, store.PUBLISHED_DIGEST_KEY: digest},
                )
                conn.execute(
                    "INSERT INTO effective_catalogs "
                    "(tenant_id, change_set_id, catalog_commit, catalog_digest, "
                    "effective_platform_release, workspace_contract_digest) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(tenant_id) DO UPDATE SET "
                    "change_set_id=excluded.change_set_id, catalog_commit=excluded.catalog_commit, "
                    "catalog_digest=excluded.catalog_digest, "
                    "effective_platform_release=excluded.effective_platform_release, "
                    "workspace_contract_digest=excluded.workspace_contract_digest, "
                    "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now')",
                    (change.tenant_id, published.change_set_id, commit, digest,
                     published.desired_platform_release, published.workspace_contract_digest),
                )
                return store._effective_catalog(conn, change.tenant_id)
        except (ChangeSetConflictError, ChangeSetNotFoundError, InvalidTransitionError) as exc:
            raise CustomizationServiceError("publish_not_available", 409) from exc
        except CustomizationServiceError:
            raise
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("record_fields_write_failed", 503) from exc

    def _harness_publish(self, change: ChangeSet, *, expected_main_sha: str | None = None) -> str:
        """Publish through the harness; expected_main_sha names a later catalog to replay onto."""
        url = os.environ.get("LEAF_AUTHOR_HARNESS_URL", "").rstrip("/")
        if not url:
            raise CustomizationServiceError("customization_harness_unavailable", 503)
        receipt = self._raw_receipt(change)
        try:
            import requests
            response = requests.post(
                f"{url}/author/publish",
                timeout=120,
                headers={"X-Harness-Secret": os.environ.get("LEAF_HARNESS_SECRET", "").strip()},
                json={"tenant_id": change.tenant_id, "receipt": receipt,
                      "expectedMainSha": expected_main_sha or change.base_commit},
            )
            response.raise_for_status()
            body = response.json()
        except Exception as exc:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
            lost = _harness_publish_lost_code(response)
            if lost == "publish_stale_base":
                # The catalog moved again in a way this addition cannot be replayed onto.
                raise CustomizationServiceError(
                    "stale_base", 409, diagnostic_code="stale_base", cause=exc,
                ) from exc
            if lost is not None:
                raise CustomizationServiceError(
                    lost, 409,
                    diagnostic_code="harness_publish_lost", cause=exc,
                ) from exc
            raise CustomizationServiceError(
                "customization_publish_incomplete", 503,
                diagnostic_code="harness_publish_failed", cause=exc,
            ) from exc
        commit = body.get("commit") if isinstance(body, Mapping) else None
        if not isinstance(commit, str):
            raise CustomizationServiceError(
                "customization_publish_incomplete", 502,
                diagnostic_code="publish_commit_not_a_string",
            )
        return commit

    def record_staged_callback(self, *, tenant_id: str, receipt: Mapping[str, Any]) -> dict[str, Any]:
        tenant_id = _tenant_id(tenant_id)
        if not deps.auth_live():
            raise CustomizationServiceError("customization_auth_required", 503)
        change_id = receipt.get("change_set_id")
        if not isinstance(change_id, str):
            raise CustomizationServiceError("invalid_staged_receipt", 422)
        try:
            change = self.store.get_change_set(tenant_id=tenant_id, change_set_id=change_id)
        except ToolRecordFieldError as exc:
            raise CustomizationServiceError("record_fields_invalid", 503) from exc
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc
        summary = None
        if change.tool_target in _CAD_PACKAGE_ROOTS and "compile_attempts" in receipt:
            summary = self._compile_summary_json(receipt, change.tool_target)
            receipt = {key: value for key, value in receipt.items() if key != "compile_attempts"}
        validated = self._validate_receipt(receipt, change)
        change, _changed = self._complete_stage(change, validated, compile_summary_json=summary)
        return {"accepted": True, "change_set_id": change.change_set_id}

    def authorize_publish_callback(
        self,
        *,
        tenant_id: str,
        receipt: Mapping[str, Any],
        expected_main_sha: str,
    ) -> dict[str, Any]:
        tenant_id = _tenant_id(tenant_id)
        if not deps.auth_live():
            raise CustomizationServiceError("customization_auth_required", 503)
        change_id = receipt.get("change_set_id")
        if not isinstance(change_id, str):
            raise CustomizationServiceError("invalid_staged_receipt", 422)
        change = self._record_fields_change(tenant_id, change_id)
        _require_publishable_target(change)
        validated = self._validate_receipt(receipt, change)
        if change.state is not ChangeState.PUBLISHING:
            raise CustomizationServiceError("publish_not_authorized", 403)
        if ((expected_main_sha != change.base_commit
                and expected_main_sha != self._addition_rebase_target(change))
                or self._raw_receipt(change) != dict(validated)):
            raise CustomizationServiceError("staged_receipt_mismatch")
        self._verify_catalog(tenant_id, change.staged_commit or "", change.catalog_digest or "")
        self._verified_record_fields(change, set())
        self._verify_record_fields_predecessor(change)
        return {"authorized": True, "change_set_id": change.change_set_id}

    @staticmethod
    def platform_release() -> str:
        return (
            os.environ.get("LEAF_PLATFORM_RELEASE", "").strip()
            or CustomizationService._release().release_id
        )

    def capture_deployment_snapshot(self, *, idempotency_key: str) -> dict[str, Any]:
        snapshot = self.store.capture_deployment_snapshot(
            platform_release=self.platform_release(),
            idempotency_key=idempotency_key,
        )
        return {
            "snapshot_id": snapshot["snapshot_id"],
            "audit_id": snapshot["audit_id"],
            "effective_catalog_release": snapshot["effective_catalog_digest"],
            "platform_release": snapshot["platform_release"],
        }

    def verify_deployment(
        self, *, snapshot_id: str, expected_effective_catalog_release: str,
        expected_platform_release: str, idempotency_key: str,
    ) -> dict[str, Any]:
        if self.platform_release() != expected_platform_release:
            raise CustomizationServiceError("platform_release_mismatch", 409)
        if snapshot_id == "bootstrap-empty":
            current = self.store.effective_catalog_snapshot()
            if current["catalogs"] or expected_effective_catalog_release != "bootstrap-empty":
                raise CustomizationServiceError("effective_catalog_mismatch", 409)
            return {
                "snapshot_id": snapshot_id,
                "effective_catalog_release": "bootstrap-empty",
                "platform_release": expected_platform_release,
                "audit_id": "bootstrap-empty-verify",
            }
        result = self.store.verify_deployment_snapshot(
            snapshot_id=snapshot_id, action="verify",
            idempotency_key=idempotency_key,
        )
        if (not result["verified"]
                or result["effective_catalog_digest"] != expected_effective_catalog_release):
            raise CustomizationServiceError("effective_catalog_mismatch", 409)
        return {
            "snapshot_id": snapshot_id,
            "effective_catalog_release": result["effective_catalog_digest"],
            "platform_release": expected_platform_release,
            "audit_id": result["audit_id"],
        }

    def restore_deployment_snapshot(
        self, *, snapshot_id: str, idempotency_key: str
    ) -> dict[str, Any]:
        result = self.store.restore_deployment_snapshot(
            snapshot_id=snapshot_id, idempotency_key=idempotency_key
        )
        return {
            "snapshot_id": snapshot_id,
            "catalog_restored": True,
            "effective_catalog_release": result["effective_catalog_digest"],
            "platform_release": result["platform_release"],
            "audit_id": result["audit_id"],
        }

    def verify_restored_deployment(
        self, *, snapshot_id: str, idempotency_key: str
    ) -> dict[str, Any]:
        snapshot = self.store.get_deployment_snapshot(snapshot_id=snapshot_id)
        if self.platform_release() != snapshot["platform_release"]:
            raise CustomizationServiceError("platform_release_mismatch", 409)
        result = self.store.verify_deployment_snapshot(
            snapshot_id=snapshot_id, action="restore_verify",
            idempotency_key=idempotency_key,
        )
        if not result["verified"]:
            raise CustomizationServiceError("effective_catalog_mismatch", 409)
        return {
            "snapshot_id": snapshot_id,
            "catalog_verified": True,
            "effective_catalog_release": result["effective_catalog_digest"],
            "platform_release": snapshot["platform_release"],
            "audit_id": result["audit_id"],
        }

    def rollback(self, *, tenant: Any, change_set_id: str, idempotency_key: str) -> dict[str, Any]:
        tenant_id = _tenant_id(tenant)
        if not enabled(6, tenant_id):
            raise CustomizationServiceError("customization_rollback_disabled", 404)
        binding = _binding(tenant)
        if binding.role not in {"owner", "editor"}:
            raise CustomizationServiceError("tenant_role_denied", 403)
        current = self._record_fields_pin(tenant_id)
        if current is None:
            raise ChangeSetNotFoundError("no effective catalog")
        target = self._record_fields_change(tenant_id, change_set_id)
        if target.state is not ChangeState.PUBLISHED:
            raise CustomizationServiceError("rollback_target_invalid")
        self._verify_catalog(tenant_id, target.staged_commit or "", target.catalog_digest or "")
        self._verified_record_fields(target, set())
        restore_commit = self._published_catalog(target, current)
        try:
            result = self.store.restore_effective_catalog(tenant_id=tenant_id, target_change_set_id=target.change_set_id,
                prior_change_set_id=current.change_set_id, idempotency_key=idempotency_key,
                expected_catalog_commit=restore_commit)
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            raise CustomizationServiceError("record_fields_write_failed", 503) from exc
        return {"contract": CONTRACT, "tenant_id": result.tenant_id, "change_set_id": result.change_set_id,
                "catalog_commit": result.catalog_commit, "catalog_digest": result.catalog_digest,
                "platform_release": result.effective_platform_release}

    def _receipt(
        self, change: ChangeSet, *, changed: tuple[str, ...] | None = None, **extra: Any
    ) -> dict[str, Any]:
        """The durable stage receipt, plus the change class when the paths are known.

        ADDITIVE and DECORATIVE ONLY. ``change_class`` is honest data for the
        change capsule (slice 9b) and the build card (slice 11): it says which
        delivery ladder a change of this shape rides, and it is NEVER a promise
        that the change lands, or lands in that time. It gates nothing, and the
        stage/confirm/publish state machine cannot read it -- adding it changes
        no transition, no refusal, and no persisted row. When the caller has not
        already validated the paths the key is simply absent; nothing recomputes
        a diff to manufacture it.
        """
        if change.tool_target not in _CAD_PACKAGE_ROOTS and (change.request_graph_input is not None
                or change.base_catalog_change_set_id is not None
                or change.catalog_record_fields_json is not None):
            self._verified_record_fields(change, set())
            try:
                removal = self.store.get_removal_request(
                    tenant_id=change.tenant_id, change_set_id=change.change_set_id
                )
            except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
                raise CustomizationServiceError("record_fields_read_failed", 503) from exc
            if removal is None:
                tool = extra.get("tool")
                if tool is None:
                    tool = self._staged_tool(change)
                extra["tool"] = self._decorate_stage_tool(change, tool)
        model_id = clean_model_id(extra.pop("model_id", None)) or self._stage_model(change)
        if model_id is not None:
            extra["model_id"] = model_id
            if isinstance(extra.get("tool"), Mapping):
                extra["tool"] = self._with_tool_model(extra["tool"], model_id)
        body = {"receipt": self._raw_receipt(change),
                **{k: v for k, v in extra.items() if v is not None}}
        if change.tool_target in _CAD_PACKAGE_ROOTS:
            self._verified_record_fields(change, set())
            body.update(target=change.tool_target, package_path=body["receipt"]["package_path"])
        # CAD packages (branch-tools/<name>/**, archicad-tools/..., revit-tools/...) are validated
        # by _verify_branch_stage_policy, not the tenant mutability vocabulary, which claims only
        # tools/** and config/**. Classifying them there reads every CAD build as "denied" ("no
        # tenant-repository mutability rule claims ...main.csx"), and the chat model then warned
        # the user that the build could not land. The class is decorative, so it is left absent.
        klass = None if change.tool_target in _CAD_PACKAGE_ROOTS else self._change_class(change, changed)
        if klass is not None:
            body["change_class"] = klass
        return body

    def _decorate_stage_tool(self, change: ChangeSet, tool: Mapping[str, Any]) -> dict[str, Any]:
        snapshot = self._verified_record_fields(change, set())
        decorated = dict(tool)
        if snapshot is not None:
            binding = parse_catalog_record_fields_json(snapshot)["tools"].get(tool.get("name"))
            if binding is not None:
                decorated["graph_input"] = binding["graph_input"]
        return decorated

    @staticmethod
    def _change_class(
        change: ChangeSet, changed: tuple[str, ...] | None
    ) -> dict[str, str] | None:
        """Classify the already-validated paths. Never raises, never gates.

        COST, measured on this host 2026-09-03: 0.63 ms per staged receipt
        (0.48 ms of it the deliberate policy re-read, 0.04 ms the classification
        of a three-path change set; 7.4 ms at the 500-path ceiling). That sits
        beside the several `git diff-tree` / `git ls-tree` subprocesses the
        validation above already spends on the same request, so it is noise on
        this path. It is NOT on any poll path: `stage_status_change` does not
        call it, because stamping a class there would buy a `diff-tree`
        subprocess per one-second poll to re-derive a value the stage receipt
        already carries.
        """
        if not changed:
            return None
        try:
            # repo=TENANT, always: `changed` is the staged TENANT change set,
            # validated against the tenant repository's own mutability policy a
            # few lines up. Handing these paths to the platform ladder would
            # classify a tenant tools/** edit as an image build.
            return change_classifier.classify_change(
                list(changed), None,
                repo=change_classifier.REPO_TENANT,
                release_id=change.desired_platform_release,
            )
        except (change_classifier.ChangeClassifierError, PlatformReleasePolicyError):
            # Decoration must never turn a valid stage receipt into an error.
            # The two callers above have already refused anything the policy
            # rejects, so reaching here means the classifier and the policy
            # disagree; the receipt is still correct without the class.
            _LOG.warning("change_class_unavailable: change_set=%s", change.change_set_id)
            return None

    @staticmethod
    def _raw_receipt(change: ChangeSet) -> dict[str, Any]:
        if not change.staged_commit or not change.catalog_digest:
            raise CustomizationServiceError("stage_not_available")
        return {"contract": CONTRACT, "tenant_id": change.tenant_id,
                "change_set_id": change.change_set_id, "state": "staged",
                "base_commit": change.base_commit, "staged_commit": change.staged_commit,
                "catalog_digest": change.catalog_digest,
                "platform_release": change.desired_platform_release,
                "workspace_contract_digest": change.workspace_contract_digest,
                "idempotency_key": change.idempotency_key,
                **(CustomizationService._branch_receipt_fields(change) if change.tool_target in _CAD_PACKAGE_ROOTS else {})}

    @staticmethod
    def _verify_catalog(tenant_id: str, commit: str, digest: str) -> None:
        bare = _bare_repo(tenant_id)
        registry = _git_blob(bare, f"{commit}:registry.json")
        if hashlib.sha256(registry).hexdigest() != digest:
            raise CustomizationServiceError("catalog_digest_mismatch")


# --- effective-catalog materialization ------------------------------------
#
# `git worktree add` is NOT safe to run twice at once on one path. git records
# the target as junk and REMOVES it on its own failure path, so the caller that
# loses the race deletes the directory the winner just populated -- measured on
# Linux at ~9% of contended attempts, and in some of those the winner's own
# `add` still exits 0. The deletion then leaves the path registered in the bare
# repo, and every later add fails for good with "is a missing but already
# registered worktree", so one lost race becomes a durable 503 for that tenant
# rather than a transient one.
#
# Hence: one add at a time per tenant repository, prune the leftovers of any
# earlier loss before retrying, and keep git's stderr for the operator.

_MATERIALIZE_ATTEMPTS = 5
_MATERIALIZE_LOCK_TIMEOUT = 60.0
# `git worktree add` writes this into the new worktree's HEAD as a placeholder
# and only replaces it once the checkout finishes, so a reader that arrives
# mid-add sees it from `rev-parse HEAD` with exit status 0. Observing it means
# "still being built", never "the wrong commit".
_NULL_OID = "0" * 40

_worktree_guard = threading.Lock()
_worktree_locks: dict[str, threading.Lock] = {}


def _harness_publish_lost_code(response: Any) -> str | None:
    """The harness's closed code for a publish that lost for good, else None.

    Never raises: a 409 whose body is unreadable or carries any other code is not
    proof of a loss, so the caller keeps it recoverable.
    """
    if getattr(response, "status_code", None) != 409:
        return None
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 - an unreadable body proves nothing
        return None
    code = body.get("error") if isinstance(body, Mapping) else None
    return (code if isinstance(code, str)
            and (code in _HARNESS_PUBLISH_LOST or code == "publish_stale_base") else None)


# leaf.host-run/v1 section 3 bounds. Every input and every harness answer is checked
# against these before it is used; anything past a bound fails closed.
HOST_RUN_TIMEOUT_S = 75.0
HOST_RUN_MAX_ARGS_BYTES = 16 * 1024
HOST_RUN_MAX_SEED_BYTES = 448 * 1024
HOST_RUN_TARGETS = frozenset({"archicad", "branch", "revit"})
HOST_RUN_MAX_UNITS_PER_M = 1_000_000.0
HOST_RUN_MAX_PACKAGE_BYTES = 1024 * 1024
HOST_RUN_MAX_FILES = 64
HOST_RUN_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
HOST_RUN_MAX_ELEMENTS = 20_000
HOST_RUN_MAX_POINTS = 200_000
HOST_RUN_MAX_OVERLAY_POLYLINES = 5_000
HOST_RUN_MAX_COORDINATE_M = 1e7
HOST_RUN_MAX_FIDELITY = 100
HOST_RUN_MAX_DIAGNOSTICS = 50
HOST_RUN_COLORS = {"Wall": "#c9a227", "Slab": "#3fb950", "Polyline": "#58a6ff"}
# Branch (AutoCAD) emulator entities. Curves arrive pre-tessellated as "points"; the point-like
# entities ("position") become canvas markers. An entity "color" (#rrggbb) wins over the default.
HOST_RUN_BRANCH_COLORS = {
    "Wall": "#c9a227", "Floor": "#3fb950", "Conduit": "#f0883e", "ModelLine": "#58a6ff",
    "Polyline": "#58a6ff", "Line": "#58a6ff", "Circle": "#d2a8ff", "Arc": "#d2a8ff",
    "Solid": "#3fb950", "AlignedDimension": "#8b949e",
}
HOST_RUN_BRANCH_MARKERS = frozenset({"DBText", "MText", "BlockReference", "DBPoint"})
HOST_RUN_MAX_MARKERS = 5_000
HOST_RUN_MAX_PLAN_LINES = 20_000
HOST_RUN_MAX_PLAN_LINE_CHARS = 2_000
HOST_RUN_MAX_DELTA_BYTES = 2 * 1024 * 1024
HOST_RUN_MAX_LOG_LINES = 200
HOST_RUN_MAX_LOG_CHARS = 500
_HOST_RUN_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
_HOST_RUN_SLUG = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
_HOST_RUN_PACKAGE_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*")
_HOST_RUN_CODE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_HOST_RUN_TYPE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_HOST_RUN_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,31}")


def _refuse_json_constant(_: str) -> Any:
    raise ValueError("non-finite number")


_HOST_RUN_TARGET_UNREAD = object()


def _host_run_staged_target(service: Any, tenant: Any, change_set_id: str) -> Any:
    """The staged change's own tool_target; 404 when it is not a host-run target.

    Runs before the package read and before the harness-config check, so a Studio
    (or unknown) target fails closed as ``stage_source_not_available`` and never
    reaches the harness. A failed lookup returns a sentinel and defers to
    ``stage_source``, which owns the authoritative (rate-charged) lookup.
    """
    store = getattr(service, "store", None)
    if store is None:
        return _HOST_RUN_TARGET_UNREAD
    try:
        change = store.get_change_set(tenant_id=_tenant_id(tenant), change_set_id=change_set_id)
    except Exception:
        return _HOST_RUN_TARGET_UNREAD
    target = getattr(change, "tool_target", None)
    if target not in HOST_RUN_TARGETS:
        raise CustomizationServiceError("stage_source_not_available", 404)
    return target


def _host_run_package_target(staged_target: Any, headers: Mapping[str, str]) -> str:
    """The run target: the staged tool_target when read, else the package header.

    Archicad packages carry no header, so the header defaults to "archicad". A header
    that disagrees with the staged tool_target, or names a non-host target, is 404.
    """
    header = headers.get("X-Leaf-Package-Target")
    if staged_target is _HOST_RUN_TARGET_UNREAD:
        target = header or "archicad"
    else:
        target = staged_target
        if header is not None and header != staged_target:
            raise CustomizationServiceError("stage_source_not_available", 404)
    if target not in HOST_RUN_TARGETS:
        raise CustomizationServiceError("stage_source_not_available", 404)
    return target


def _host_run_package_files(data: bytes, headers: Mapping[str, str], *,
                            require_entry: bool = True) -> tuple[str, dict[str, str]]:
    """Unpack the staged package zip that stage_source built into {relative path: UTF-8 text}.

    Bounded by the harness limits (<= 1 MiB, <= 64 files) before any member is read.
    ``require_entry=False`` (manifest reads) needs only tool.json.
    """
    match = re.fullmatch(r'attachment; filename="([^"/\\]{1,80})\.zip"', headers.get("Content-Disposition", ""))
    if match is None or not _HOST_RUN_SLUG.fullmatch(match.group(1)):
        raise CustomizationServiceError("host_run_failed", 502)
    slug = match.group(1)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if not members or len(members) > HOST_RUN_MAX_FILES:
                raise CustomizationServiceError("host_run_package_unsupported", 422)
            if sum(member.file_size for member in members) > HOST_RUN_MAX_PACKAGE_BYTES:
                raise CustomizationServiceError("host_run_package_unsupported", 422)
            files: dict[str, str] = {}
            total = 0
            for member in members:
                name = member.filename
                if member.is_dir() or not name.startswith(slug + "/"):
                    raise CustomizationServiceError("host_run_failed", 502)
                relative = name[len(slug) + 1:]
                if (not _HOST_RUN_PACKAGE_FILE.fullmatch(relative) or len(relative) > 200
                        or any(part in {".", ".."} for part in relative.split("/"))
                        or relative in files):
                    raise CustomizationServiceError("host_run_package_unsupported", 422)
                content = archive.read(member)
                total += len(content)
                if total > HOST_RUN_MAX_PACKAGE_BYTES:
                    raise CustomizationServiceError("host_run_package_unsupported", 422)
                try:
                    files[relative] = content.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise CustomizationServiceError("host_run_package_unsupported", 422) from exc
    except zipfile.BadZipFile as exc:
        raise CustomizationServiceError("host_run_failed", 502) from exc
    if "tool.json" not in files or (require_entry and "main.csx" not in files):
        raise CustomizationServiceError("host_run_failed", 502)
    return slug, files


# Public read-only scripts emitted by the four fixed Archicad recipes at c161db7f.
# Keep historical mappings immutable. Never forward free-form commit or manifest fields.
_STAGED_LIBRARY = {
    "ef8bf4149133ad027adf8a494ad0b1db6dc13927f82b7056529f3794429abd2e": (
        "leaf.recipe.archicad.selection-count", "1.0.5",
        "sha256:089c73f0bc988e2ef671ffbcbe94fd470c8f8aaa246c413f134cb8f06126ebdb",
    ),
    "4fb1ee1c711adba1a7d96d730984ca361f3d94a19dbad037bbbb932cdddd5de0": (
        "leaf.recipe.archicad.glass-schedule", "1.0.0",
        "sha256:2d97a914a86324f8f0d93ab7c656cb28c88086693affa6ee56e50fb3a85c5e0e",
    ),
    "8ee275f33f4defd52c02133593b7e3b30e9b21ab2aa7a77e50b0c27f0c4b5137": (
        "leaf.recipe.archicad.clash-report", "1.0.0",
        "sha256:07867785052885a17b0fd3f83749466ac105958724ab6206abbafa11ed6a70cf",
    ),
    "75c8ad047234eace1092fc12ab6a27013ad46691ac332a812ec76828182adceb": (
        "leaf.recipe.archicad.selection-schedule", "1.0.2",
        "sha256:a719bc08a059a3cf07f6ac1fa98575d224b84d7a1c3c1683eb92c29778e38a97",
    ),
}


def _solar_library_recipe(script: str) -> tuple[str, str, str] | None:
    # R06 emits three numeric declarations, then an immutable program. Never
    # treat a package name, arbitrary preamble or trailer alone as provenance.
    if not script.startswith("int w = "):
        return None
    lines = script.split("\n", 3)
    if len(lines) != 4 or any(len(line) > 2048 for line in lines[:3]):
        return None
    if not re.fullmatch(r"int w = [1-9][0-9]{0,8}, h = [1-9][0-9]{0,8};", lines[0]):
        return None
    for line, name in zip(lines[1:3], ("blocked", "defaults")):
        match = re.fullmatch(rf"var {name} = new int\[\] \{{ ([0-9, ]*) \}};", line)
        if not match:
            return None
        values = match[1].split(", ") if match[1] else []
        if any(not re.fullmatch(r"0|[1-9][0-9]{0,8}", v) for v in values):
            return None
        if (name == "blocked" and (len(values) > 132 or len(values) % 4)) or (name == "defaults" and len(values) != 6):
            return None
    if hashlib.sha256(lines[3].encode()).hexdigest() != "3a84a8bfb9f95f1d4ab56528263862311889821eba15def8f18462b3e76ef5ab":
        return None
    return ("leaf.recipe.archicad.solar-field", "1.0.0",
            "sha256:50fec53f458597b6f165d61d7022ed25644e4339ae686168c3b343817f22309c")


def _staged_library(tenant: Any, commit: str | None, files: Mapping[str, str], capabilities: Any) -> dict[str, Any]:
    if (not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit)
            or set(files) != {"main.csx", "tool.json"}):
        return {}
    if capabilities == ["drawing.read"]:
        recipe = _STAGED_LIBRARY.get(hashlib.sha256(files["main.csx"].encode()).hexdigest())
    elif capabilities == []:
        recipe = _solar_library_recipe(files["main.csx"])
    else:
        return {}
    if recipe is None:
        return {}
    ref, version, digest = recipe
    pin = {"version": version, "digest": digest, "visibility": "public"}
    lock = {"entries": {ref: pin}}
    package_hash = _branch_preview_digest(files)
    expected = [f"Studio-Package-SHA256: {package_hash}",
                "Studio-Library-Lock: " + json.dumps(lock, separators=(",", ":"))]
    try:
        # The caller already authorized and read these bytes from this tenant and commit.
        trailers = _git(_bare_repo(_tenant_id(tenant)), "--no-replace-objects", "show", "-s",
                        "--format=%(trailers:only)", commit, "--")
    except (CustomizationServiceError, UnicodeError):
        return {}
    if trailers.splitlines() != expected:
        return {}
    return {"library_record": {"package_sha256": package_hash, "lock": lock}}


def _branch_preview_digest(files: Mapping[str, str]) -> str:
    """Use the registry's file digest, independent of ZIP timestamps and emulator claims."""
    from branch_tools.vendor.cad_tool_package.runner import package_digest

    return package_digest({name: text.encode("utf-8") for name, text in files.items()})


def _host_run_post(url: str, secret: str, tenant_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """POST /internal/host-run; read at most 4 MiB within the 75 s budget; parse one JSON object."""
    import requests

    deadline = time.monotonic() + HOST_RUN_TIMEOUT_S
    response = None
    try:
        try:
            response = requests.post(
                f"{url}/internal/host-run", json=payload, timeout=HOST_RUN_TIMEOUT_S,
                headers={"X-Harness-Secret": secret, "X-Tenant-Id": tenant_id,
                         "Accept-Encoding": "identity"},
                stream=True, allow_redirects=False,
            )
        except requests.ConnectTimeout as exc:
            raise CustomizationServiceError("host_emulator_unavailable", 503) from exc
        except requests.Timeout as exc:
            raise CustomizationServiceError("host_run_timeout", 504) from exc
        except requests.RequestException as exc:
            raise CustomizationServiceError("host_emulator_unavailable", 503) from exc
        status = response.status_code
        if status != 200:
            if status == 400:
                raise CustomizationServiceError("invalid_host_run_request", 422)
            if status in (404, 503):
                raise CustomizationServiceError("host_emulator_unavailable", 503)
            if status == 504:
                raise CustomizationServiceError("host_run_timeout", 504)
            raise CustomizationServiceError("host_run_failed", 502)
        length = (response.headers or {}).get("Content-Length")
        if length is not None and (not re.fullmatch(r"[0-9]{1,8}", str(length))
                                   or int(length) > HOST_RUN_MAX_RESPONSE_BYTES):
            raise CustomizationServiceError("host_run_failed", 502)
        chunks: list[bytes] = []
        received = 0
        try:
            for chunk in response.iter_content(chunk_size=65536):
                if type(chunk) is not bytes:
                    raise CustomizationServiceError("host_run_failed", 502)
                received += len(chunk)
                if received > HOST_RUN_MAX_RESPONSE_BYTES:
                    raise CustomizationServiceError("host_run_failed", 502)
                if time.monotonic() > deadline:
                    raise CustomizationServiceError("host_run_timeout", 504)
                chunks.append(chunk)
        except requests.Timeout as exc:
            raise CustomizationServiceError("host_run_timeout", 504) from exc
        except requests.RequestException as exc:
            raise CustomizationServiceError("host_run_failed", 502) from exc

        def no_constants(_: str) -> Any:
            raise ValueError("non-finite number")

        try:
            body = json.loads(b"".join(chunks).decode("utf-8"), parse_constant=no_constants)
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise CustomizationServiceError("host_run_failed", 502) from exc
        if not isinstance(body, dict):
            raise CustomizationServiceError("host_run_failed", 502)
        return body
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:  # noqa: BLE001 - closing must never mask the outcome
                pass


def _host_run_point(value: Any, scale: float) -> list[float]:
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(type(axis) not in (int, float) or not math.isfinite(axis)
                   or abs(axis) > HOST_RUN_MAX_COORDINATE_M for axis in value)):
        raise CustomizationServiceError("host_run_failed", 502)
    return [value[0] * scale, value[1] * scale]


def _host_run_fidelity(value: Any) -> list[dict[str, str]]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > HOST_RUN_MAX_FIDELITY:
        raise CustomizationServiceError("host_run_failed", 502)
    notes = []
    for item in value:
        if (not isinstance(item, dict) or not isinstance(item.get("code"), str)
                or not _HOST_RUN_CODE.fullmatch(item["code"])
                or not isinstance(item.get("message", ""), str)):
            raise CustomizationServiceError("host_run_failed", 502)
        notes.append({"code": item["code"], "message": item.get("message", "")[:500]})
    return notes


def _host_run_diagnostics(value: Any) -> list[dict[str, Any]]:
    """Informational only (a failed run): malformed entries are normalized, never trusted."""
    if not isinstance(value, list):
        return []
    diagnostics = []
    for item in value[:HOST_RUN_MAX_DIAGNOSTICS]:
        if not isinstance(item, dict):
            continue
        code, file, line = item.get("code"), item.get("file"), item.get("line")
        message = item.get("message")
        column, severity = item.get("column"), item.get("severity")
        valid_line = type(line) is int and 0 < line <= 10_000_000
        diagnostics.append({
            "code": code if isinstance(code, str) and _ARCHICAD_DIAGNOSTIC_CODE.fullmatch(code) else "unparsed",
            "file": file if isinstance(file, str) and _DIAGNOSTIC_FILE.fullmatch(file) else "unknown",
            "line": line if valid_line else 0,
            **({"column": column} if valid_line and type(column) is int and 0 < column <= 10_000_000 else {}),
            **({"severity": severity.lower()} if isinstance(severity, str) and len(severity) <= 7
               and severity.lower() in {"error", "fatal", "warning", "info", "note", "hint"} else {}),
            **({"message": message[:300]} if isinstance(message, str) else {}),
        })
    return diagnostics


_HOST_RUN_LABELS = {"archicad": "Archicad", "branch": "AutoCAD", "revit": "Revit"}


def _host_run_plan_lines(value: Any) -> list[str]:
    """LeafApplyMutations plan lines (APS final check). Bounded, one line per entry."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > HOST_RUN_MAX_PLAN_LINES:
        raise CustomizationServiceError("host_run_failed", 502)
    for line in value:
        if (not isinstance(line, str) or len(line) > HOST_RUN_MAX_PLAN_LINE_CHARS
                or "\n" in line or "\r" in line):
            raise CustomizationServiceError("host_run_failed", 502)
    return list(value)


def _host_run_delta(value: Any) -> dict[str, list[Any]]:
    """Created/updated/erased entity records for the client-side test session (Undo)."""
    if value is None:
        return {"created": [], "updated": [], "erased": []}
    if (not isinstance(value, dict) or not set(value) <= {"created", "updated", "erased"}
            or any(not isinstance(value.get(key, []), list) for key in ("created", "updated", "erased"))):
        raise CustomizationServiceError("host_run_failed", 502)
    delta = {key: value.get(key, []) for key in ("created", "updated", "erased")}
    if len(json.dumps(delta, separators=(",", ":")).encode("utf-8")) > HOST_RUN_MAX_DELTA_BYTES:
        raise CustomizationServiceError("host_run_failed", 502)
    return delta


def _host_run_branch_overlay(elements: list[Any], units_per_m: float,
                             fidelity: list[dict[str, str]]) -> tuple[dict[str, int], dict[str, Any]]:
    """Branch (AutoCAD) and Revit emulator entities -> overlay polylines and markers.

    One pass, O(total points), bounded by the emulator caps and the overlay caps.
    """
    counts: dict[str, int] = {}
    polylines: list[dict[str, Any]] = []
    markers: list[dict[str, Any]] = []
    drawable = 0
    points_seen = 0
    for element in elements:
        if not isinstance(element, dict):
            raise CustomizationServiceError("host_run_failed", 502)
        kind = element.get("type")
        if not isinstance(kind, str) or not _HOST_RUN_TYPE.fullmatch(kind):
            raise CustomizationServiceError("host_run_failed", 502)
        if kind not in counts and len(counts) >= 64:
            raise CustomizationServiceError("host_run_failed", 502)
        counts[kind] = counts.get(kind, 0) + 1
        color = element.get("color")
        if color is not None and not (isinstance(color, str) and _HOST_RUN_COLOR.fullmatch(color)):
            raise CustomizationServiceError("host_run_failed", 502)
        if kind in HOST_RUN_BRANCH_MARKERS:
            position = element.get("position")
            if position is None:
                continue
            if len(markers) >= HOST_RUN_MAX_MARKERS:
                continue
            label = element.get("text") if isinstance(element.get("text"), str) else (
                element.get("name") if isinstance(element.get("name"), str) else kind)
            marker = {"pt": _host_run_point(position, units_per_m), "label": label[:200]}
            outline = element.get("preview_outline")
            if kind == "BlockReference" and outline is not None:
                if not isinstance(outline, list) or not 3 <= len(outline) <= 256:
                    raise CustomizationServiceError("host_run_failed", 502)
                points_seen += len(outline)
                if points_seen > HOST_RUN_MAX_POINTS:
                    raise CustomizationServiceError("host_run_failed", 502)
                marker["preview_outline"] = [_host_run_point(point, units_per_m) for point in outline]
                if isinstance(element.get("handle"), str):
                    marker["preview_handle"] = element["handle"]
            markers.append(marker)
            continue
        raw = element.get("points")
        if raw is None:
            continue
        if not isinstance(raw, list) or len(raw) < 2:
            raise CustomizationServiceError("host_run_failed", 502)
        points_seen += len(raw)
        if points_seen > HOST_RUN_MAX_POINTS:
            raise CustomizationServiceError("host_run_failed", 502)
        drawable += 1
        if len(polylines) >= HOST_RUN_MAX_OVERLAY_POLYLINES:
            continue
        pts = [_host_run_point(point, units_per_m) for point in raw]
        if element.get("closed") is True and pts[0] != pts[-1]:
            pts.append(list(pts[0]))
        polylines.append({"pts": pts, "color": (color or HOST_RUN_BRANCH_COLORS.get(kind, "#58a6ff")).lower()})
    if drawable > len(polylines):
        fidelity.append({
            "code": "overlay_truncated",
            "message": f"Showing {len(polylines)} of {drawable} shapes on the canvas.",
        })
    return counts, {"polylines": polylines, "markers": markers}


def _hex_to_rgb(value: Any) -> list[int] | None:
    if not isinstance(value, str) or len(value) != 7 or not value.startswith("#"):
        return None
    try:
        return [int(value[1:3], 16), int(value[3:5], 16), int(value[5:7], 16)]
    except ValueError:
        return None


def _host_run_log(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value[:HOST_RUN_MAX_LOG_LINES]:
        if isinstance(item, str):
            out.append(item[:HOST_RUN_MAX_LOG_CHARS])
    return out


def _host_run_branch_intake_patch(elements: list[Any], units_per_m: float) -> dict[str, Any]:
    """Map validated Branch emulator elements into an IntakeData-compatible patch for CadCanvas."""
    layers_seen: set[str] = set()
    polylines: list[dict[str, Any]] = []
    circles: list[dict[str, Any]] = []
    arcs: list[dict[str, Any]] = []
    texts: list[dict[str, Any]] = []
    inserts: list[dict[str, Any]] = []
    hatches: list[dict[str, Any]] = []
    entity_props: dict[str, dict[str, Any]] = {}

    for element in elements:
        if not isinstance(element, dict):
            continue
        kind = element.get("type")
        if not isinstance(kind, str):
            continue
        layer = element.get("layer") if isinstance(element.get("layer"), str) and element.get("layer") else "0"
        layers_seen.add(layer)
        handle = element.get("handle") if isinstance(element.get("handle"), str) else None
        rgb = _hex_to_rgb(element.get("color"))
        linetype = element.get("linetype") if isinstance(element.get("linetype"), str) and element.get("linetype") else None
        if handle and (rgb is not None or linetype):
            prop: dict[str, Any] = {}
            if rgb is not None:
                prop["rgb"] = rgb
            if linetype:
                prop["linetype"] = linetype
            entity_props[handle] = prop

        if kind == "Circle" and isinstance(element.get("center"), list) and isinstance(element.get("radius"), (int, float)):
            if len(circles) < HOST_RUN_MAX_OVERLAY_POLYLINES:
                r = float(element["radius"]) / units_per_m
                if math.isfinite(r) and r > 0:
                    entry: dict[str, Any] = {
                        "layer": layer,
                        "c": _host_run_point(element["center"], units_per_m),
                        "r": round(r, 6),
                    }
                    if handle:
                        entry["handle"] = handle
                    if rgb is not None:
                        entry["color"] = rgb
                    circles.append(entry)
            continue

        if kind == "Arc" and isinstance(element.get("center"), list) and isinstance(element.get("radius"), (int, float)):
            if len(arcs) < HOST_RUN_MAX_OVERLAY_POLYLINES:
                r = float(element["radius"]) / units_per_m
                sa = element.get("start_angle")
                ea = element.get("end_angle")
                if math.isfinite(r) and r > 0 and isinstance(sa, (int, float)) and isinstance(ea, (int, float)):
                    entry = {
                        "layer": layer,
                        "c": _host_run_point(element["center"], units_per_m),
                        "r": round(r, 6),
                        "start_deg": round(math.degrees(float(sa)), 6),
                        "end_deg": round(math.degrees(float(ea)), 6),
                    }
                    if handle:
                        entry["handle"] = handle
                    if rgb is not None:
                        entry["color"] = rgb
                    arcs.append(entry)
            continue

        if kind in ("DBText", "MText") and isinstance(element.get("position"), list):
            if len(texts) < HOST_RUN_MAX_MARKERS:
                text_str = element.get("text") if isinstance(element.get("text"), str) else ""
                h = element.get("height")
                height = round(float(h) / units_per_m, 6) if isinstance(h, (int, float)) and math.isfinite(float(h)) and float(h) > 0 else 1.0
                rot_rad = element.get("rotation")
                rot_deg = round(math.degrees(float(rot_rad)), 6) if isinstance(rot_rad, (int, float)) and math.isfinite(float(rot_rad)) else 0.0
                entry = {
                    "kind": "MTEXT" if kind == "MText" else "TEXT",
                    "layer": layer,
                    "pt": _host_run_point(element["position"], units_per_m),
                    "text": text_str[:500],
                    "height": height,
                    "rot": rot_deg,
                }
                if handle:
                    entry["handle"] = handle
                w = element.get("width")
                if isinstance(w, (int, float)) and math.isfinite(float(w)) and float(w) > 0:
                    entry["width"] = round(float(w) / units_per_m, 6)
                if rgb is not None:
                    entry["color"] = rgb
                texts.append(entry)
            continue

        if kind == "BlockReference" and isinstance(element.get("position"), list) and isinstance(element.get("name"), str):
            if len(inserts) < HOST_RUN_MAX_MARKERS:
                rot_rad = element.get("rotation")
                rot_deg = round(math.degrees(float(rot_rad)), 6) if isinstance(rot_rad, (int, float)) and math.isfinite(float(rot_rad)) else 0.0
                entry = {
                    "layer": layer,
                    "name": element["name"][:200],
                    "pt": _host_run_point(element["position"], units_per_m),
                    "rot": rot_deg,
                }
                if handle:
                    entry["handle"] = handle
                raw_scale = element.get("scale")
                if isinstance(raw_scale, list) and len(raw_scale) >= 2 and all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in raw_scale[:3]):
                    entry["scale"] = [round(float(v), 6) for v in raw_scale[:3]]
                inserts.append(entry)
            continue

        if kind == "Solid" and isinstance(element.get("points"), list) and len(element["points"]) >= 3:
            if len(hatches) < HOST_RUN_MAX_OVERLAY_POLYLINES:
                pts = [_host_run_point(pt, units_per_m) for pt in element["points"]]
                entry = {
                    "layer": layer,
                    "solid": True,
                    "loops": [pts],
                }
                if handle:
                    entry["handle"] = handle
                if rgb is not None:
                    entry["color"] = rgb
                hatches.append(entry)
            continue

        raw_pts = element.get("points")
        if isinstance(raw_pts, list) and len(raw_pts) >= 2 and len(polylines) < HOST_RUN_MAX_OVERLAY_POLYLINES:
            pts = [_host_run_point(pt, units_per_m) for pt in raw_pts]
            entry = {
                "layer": layer,
                "pts": pts,
                "closed": bool(element.get("closed") is True),
            }
            if handle:
                entry["handle"] = handle
            if rgb is not None:
                entry["color"] = rgb
            polylines.append(entry)

    patch: dict[str, Any] = {
        "layers": sorted(layers_seen),
        "polylines": polylines,
        "circles": circles,
        "arcs": arcs,
        "texts": texts,
        "inserts": inserts,
        "hatches": hatches,
    }
    if entity_props:
        patch["entity_props"] = entity_props
    return patch


def _host_run_envelope(body: Mapping[str, Any], slug: str, units_per_m: float,
                       elapsed_ms: int, *, host: str = "archicad") -> dict[str, Any]:
    """Map the C1 emulator object to a Studio tool envelope (engine/envelope_schema.json).

    One pass over the elements, O(total points), bounded by the emulator caps.
    """
    from envelopes import ErrorCode, error_obj

    tool = body.get("tool", slug)
    # A C1 refusal ({"ok": false, "error": "emulator_cap_exceeded"}) may omit mode; a success
    # must carry mode "emulate", and any mode present must be "emulate".
    mode = body.get("mode", None if body.get("ok") is False else "")
    if tool != slug or mode not in ("emulate", None):
        raise CustomizationServiceError("host_run_failed", 502)
    version = body.get("version")
    if not (isinstance(version, str) and _HOST_RUN_VERSION.fullmatch(version)):
        version = None
    ms = body.get("ms")
    timing_ms = ms if type(ms) in (int, float) and math.isfinite(ms) and 0 <= ms <= 3_600_000 else elapsed_ms
    fidelity = _host_run_fidelity(body.get("fidelity"))
    if body.get("ok") is not True:
        if body.get("ok") is not False:
            raise CustomizationServiceError("host_run_failed", 502)
        code = body.get("error")
        code = code if isinstance(code, str) and _HOST_RUN_CODE.fullmatch(code) else (
            body.get("decision") if isinstance(body.get("decision"), str)
            and _HOST_RUN_CODE.fullmatch(body["decision"]) else "host_run_failed")
        # Missing delta is not evidence of a clean refusal. Only report no edits
        # when the Branch emulator explicitly returned all three empty lists.
        empty_delta = {"created": [], "updated": [], "erased": []}
        guidance = {
            "grid_no_fit": "No whole panel fits inside the roof setback. "
                           "Check the panel dimensions, setback and drawing units.",
            "offset_outside_boundary": "The offset could not stay inside the boundary. "
                                       "Try a smaller distance and check the drawing units.",
            "invalid_setback": "Use a setback greater than zero and separate layers "
                               "for the original boundary and the setback.",
            "invalid_boundary": "Check the outline for crossing edges or a flat shape. "
                                "Use a closed outline that encloses an area.",
        }
        if (host == "branch" and code in guidance and mode == "emulate"
                and body.get("delta") == empty_delta):
            return {
                "ok": False, "tool": slug, "version": version or "", "timing_ms": timing_ms,
                "result": {"host": host, "emulated": True, "error_code": code,
                           "delta": empty_delta, "fidelity": fidelity, "diagnostics": []},
                "overlay": None,
                "error": error_obj(ErrorCode.BAD_PARAMS,
                                   guidance[code] + " No drawing objects changed.", retryable=False),
            }
        prompt = body.get("prompt") if code == "prompt_required" and isinstance(body.get("prompt"), dict) else None
        return {
            "ok": False, "tool": slug, "version": version or "", "timing_ms": timing_ms,
            "result": {"host": host, "emulated": True, "error_code": code,
                       "diagnostics": _host_run_diagnostics(body.get("diagnostics")),
                       "fidelity": fidelity,
                       "log": _host_run_log(body.get("log")),
                       **({"prompt": prompt} if prompt is not None else {})},
            "overlay": None,
            "error": error_obj(ErrorCode.WORKITEM_FAILED,
                               f"The tool did not finish in Studio's {_HOST_RUN_LABELS.get(host, host)} "
                               f"emulator ({code}).",
                               retryable=False),
        }
    if version is None:
        raise CustomizationServiceError("host_run_failed", 502)
    if host != "archicad":
        calls = body.get("revit_calls", 0) if host == "revit" else None
        if host == "revit" and (type(calls) is not int or not 0 <= calls <= 10_000_000):
            raise CustomizationServiceError("host_run_failed", 502)
        elements = body.get("elements", [])
        if not isinstance(elements, list) or len(elements) > HOST_RUN_MAX_ELEMENTS:
            raise CustomizationServiceError("host_run_failed", 502)
        delta = _host_run_delta(body.get("delta"))
        plan_lines = _host_run_plan_lines(body.get("plan_lines"))
        counts, overlay = _host_run_branch_overlay(elements, units_per_m, fidelity)
        log_lines = _host_run_log(body.get("log"))
        intake_patch = _host_run_branch_intake_patch(elements, units_per_m) if host == "branch" else None
        return {
            "ok": True, "tool": slug, "version": version, "timing_ms": timing_ms,
            "result": {"host": host, "emulated": True, "returned": body.get("returned"),
                       "element_counts": counts, "fidelity": fidelity,
                       "delta": delta, "plan_lines": plan_lines,
                       "log": log_lines,
                       **({"intake_patch": intake_patch} if intake_patch is not None else {}),
                       **({"revit_calls": calls} if host == "revit" else {})},
            "overlay": overlay,
            "error": None,
        }
    calls = body.get("archicad_calls", 0)
    if type(calls) is not int or not 0 <= calls <= 10_000_000:
        raise CustomizationServiceError("host_run_failed", 502)
    elements = body.get("elements", [])
    if not isinstance(elements, list) or len(elements) > HOST_RUN_MAX_ELEMENTS:
        raise CustomizationServiceError("host_run_failed", 502)
    counts: dict[str, int] = {}
    polylines: list[dict[str, Any]] = []
    drawable = 0
    points_seen = 0
    for element in elements:
        if not isinstance(element, dict):
            raise CustomizationServiceError("host_run_failed", 502)
        kind = element.get("type")
        if not isinstance(kind, str) or not _HOST_RUN_TYPE.fullmatch(kind):
            raise CustomizationServiceError("host_run_failed", 502)
        if kind not in counts and len(counts) >= 64:
            raise CustomizationServiceError("host_run_failed", 502)
        counts[kind] = counts.get(kind, 0) + 1
        if kind not in HOST_RUN_COLORS:
            continue
        raw = element.get("points" if kind == "Polyline" else "outline")
        if not isinstance(raw, list) or len(raw) < 2:
            raise CustomizationServiceError("host_run_failed", 502)
        points_seen += len(raw)
        if points_seen > HOST_RUN_MAX_POINTS:
            raise CustomizationServiceError("host_run_failed", 502)
        drawable += 1
        if len(polylines) >= HOST_RUN_MAX_OVERLAY_POLYLINES:
            continue  # past the overlay cap: counted for the truncation note, point count still capped
        pts = [_host_run_point(point, units_per_m) for point in raw]
        closed = kind != "Polyline" or element.get("closed") is True
        if closed and pts[0] != pts[-1]:
            pts.append(list(pts[0]))
        polylines.append({"pts": pts, "color": HOST_RUN_COLORS[kind]})
    if drawable > len(polylines):
        fidelity.append({
            "code": "overlay_truncated",
            "message": f"Showing {len(polylines)} of {drawable} shapes on the canvas.",
        })
    return {
        "ok": True, "tool": slug, "version": version, "timing_ms": timing_ms,
        "result": {"host": "archicad", "emulated": True, "returned": body.get("returned"),
                   "element_counts": counts, "fidelity": fidelity, "archicad_calls": calls},
        "overlay": {"polylines": polylines},
        "error": None,
    }


def _unavailable(
    diagnostic_code: str, *, cause: BaseException | None = None,
) -> CustomizationServiceError:
    """Construct safe diagnostics before logging the client-safe 503."""
    error = CustomizationServiceError(
        "effective_catalog_unavailable", 503,
        diagnostic_code=diagnostic_code, cause=cause,
    )
    _LOG.warning(
        "effective_catalog_unavailable: detail=%s exception_type=%s",
        error.diagnostic_code, error.exception_type,
    )
    return error


def _tenant_worktree_lock(bare: Path) -> threading.Lock:
    """One in-process lock per tenant repository.

    Keyed on the bare repo rather than the target path so that two different
    pinned commits for one tenant cannot add concurrently -- `worktree prune`
    below would otherwise be free to delete a sibling add still in flight.
    """
    key = str(bare)
    with _worktree_guard:
        lock = _worktree_locks.get(key)
        if lock is None:
            lock = _worktree_locks[key] = threading.Lock()
        return lock


# The errnos that mean "someone else holds it". Everything else is a lock that
# waiting cannot win.
_LOCK_CONTENDED = frozenset(
    code for code in (
        getattr(errno, "EACCES", None),
        getattr(errno, "EAGAIN", None),
        getattr(errno, "EWOULDBLOCK", None),
        getattr(errno, "EDEADLK", None),
        getattr(errno, "EDEADLOCK", None),
    ) if code is not None
)


def _try_os_lock(handle) -> bool:
    """Take an exclusive OS lock on an open file, without blocking.

    Returns False only for genuine contention. An error no amount of waiting
    can clear -- a bad descriptor, exhausted lock resources, a filesystem that
    does not implement locking -- is raised immediately instead, because
    retrying it for the full timeout and then reporting "held by another
    worker" would name a holder that does not exist. Misreporting the cause of
    a failure is the exact fault this change set exists to remove.
    """
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif msvcrt is not None:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        # Otherwise there is no OS lock on this platform and the in-process
        # lock is the only guard, which still covers the threaded case this was
        # written for.
        return True
    except OSError as exc:
        if exc.errno in _LOCK_CONTENDED:
            return False
        raise


@contextmanager
def _exclusive_materialize(bare: Path, lock_path: Path):
    """Serialize materialization for one tenant across threads AND processes.

    The cross-process half is an advisory lock on an open file descriptor, not
    a lock directory with a staleness heuristic. That choice is the whole point:
    the kernel drops the lock when the descriptor closes, including when the
    holder is killed, so a crashed worker cannot wedge the tenant AND nothing
    ever has to guess whether a live holder is dead.

    Guessing is unsound at any threshold. Evicting a holder that is merely slow
    puts two `git worktree add` calls on one path, which is precisely the
    failure this lock exists to prevent; no ownership tagging of the eviction
    repairs that, because by then both are already inside. So there is no
    eviction here at all -- the failure mode is designed out rather than
    handled.

    The lock file is created once and never unlinked. Removing it would let a
    later caller open a fresh inode while a holder still owns the old one, and
    two holders would again run at once.
    """
    deadline = time.monotonic() + _MATERIALIZE_LOCK_TIMEOUT
    # Bounded, so a queue of in-process callers cannot wait without a limit
    # before the cross-process deadline below even starts counting.
    lock = _tenant_worktree_lock(bare)
    if not lock.acquire(timeout=_MATERIALIZE_LOCK_TIMEOUT):
        raise _unavailable(
            "catalog_process_lock_timeout"
        )
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+b") as handle:
            while not _try_os_lock(handle):
                if time.monotonic() >= deadline:
                    raise _unavailable(
                        "catalog_worker_lock_timeout"
                    )
                time.sleep(0.05)
            # Closing the handle releases the OS lock on every exit path,
            # including an exception in the body and including process death.
            yield
    finally:
        lock.release()


def _worktree_add(bare: Path, target: Path, commit: str) -> subprocess.CompletedProcess:
    """Add the detached worktree, capturing output without logging it."""
    return subprocess.run(
        ["git", "-c", "core.autocrlf=false", *_git_trust(bare, target),
         "--git-dir", str(bare),
         "worktree", "add", "--detach", str(target), commit],
        text=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=20,
    )


def _discard_timed_out_add(target: Path) -> SimpleNamespace:
    """Throw away the tree a timed-out `git worktree add` may have left behind.

    Neither accepting nor immediately 503-ing is right here.

    Accepting is unsafe: subprocess.run KILLS git on timeout, and git sets HEAD
    before the checkout has finished writing files, while the digest check only
    covers registry.json. A tree killed after registry.json but before tools/
    would verify perfectly clean and serve an incomplete catalog.

    Raising straight out is also wrong: a slow-but-otherwise-fine box then turns
    a materializable catalog into a false 503.

    So discard and hand back a synthetic failure, letting the SAME prune+retry
    path a hard failure gets try again from a clean slate. A tenant on a slow box
    still gets its catalog; a torn tree is never served. Only when the retry also
    blows the budget does this become a 503, which by then is honest.

    Safe to delete: the caller holds the exclusive materialize lock and checked
    that `target` did not exist on entry, so this tree is ours. The stale
    worktree registration it leaves behind is exactly what the prune step below
    already exists to clear.
    """
    shutil.rmtree(target, ignore_errors=True)
    return SimpleNamespace(returncode=124, stderr="git worktree add timed out")


def _dangling_worktree(target: Path, bare: Path) -> bool:
    """Return true only for a valid pointer into bare/worktrees, a readable bare,
    an absent listing entry, and two stat misses separated by a recheck delay.

    Any doubt (OSError other than the required missing-path evidence,
    unexpected layout, or unreadable listing) returns False so nothing is moved.
    """
    try:
        dotgit = target / ".git"
        if not dotgit.is_file():
            return False
        lines = dotgit.read_text(encoding="utf-8").splitlines()
        if len(lines) != 1 or not lines[0].startswith("gitdir: "):
            return False
        raw = lines[0][8:].strip()
        if not raw:
            return False
        gitdir = Path(raw)
        if not gitdir.is_absolute():
            gitdir = target / gitdir
        if os.path.normcase(os.path.realpath(gitdir.parent)) != os.path.normcase(
            os.path.realpath(bare / "worktrees")
        ):
            return False
        if not (bare / "HEAD").is_file():
            return False
        try:
            if gitdir.name in os.listdir(bare / "worktrees"):
                return False
        except FileNotFoundError:
            pass  # The readable bare above makes a missing worktrees directory safe.
        try:
            gitdir.stat()
        except FileNotFoundError:
            pass
        else:
            return False
        time.sleep(_DANGLING_RECHECK_S)
        try:
            gitdir.stat()
        except FileNotFoundError:
            return True
    except (OSError, UnicodeError, ValueError):
        return False
    return False


def _materialize_worktree(bare: Path, target: Path, commit: str) -> None:
    """Ensure `target` holds `commit`, serialized against every other worker."""
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.parent / ".materialize.lock"
    with _exclusive_materialize(bare, lock_path):
        if target.exists():
            if not _dangling_worktree(target, bare):
                return  # another holder materialized it while we waited
            try:
                os.replace(
                    target, target.with_name(f"{target.name}.dangling-{time.time_ns()}"),
                )
            except OSError as exc:
                raise _unavailable("catalog_dangling_move_failed", cause=exc)
            _LOG.warning("effective_catalog_worktree_dangling: moved_aside")
        add_cause = None
        try:
            first = _worktree_add(bare, target, commit)
        except subprocess.TimeoutExpired as exc:
            add_cause = exc
            first = _discard_timed_out_add(target)
        if first.returncode == 0 or target.exists():
            return
        # A lost race or a crash can leave the path registered but absent, and
        # git then refuses every add on it until the registration is pruned.
        prune = subprocess.run(
            ["git", *_git_trust(bare), "--git-dir", str(bare), "worktree", "prune"],
            text=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=20,
        )
        try:
            retry = _worktree_add(bare, target, commit)
        except subprocess.TimeoutExpired as exc:
            add_cause = exc
            # Twice over budget is a real environment problem, not a blip. Discard
            # so no torn tree is left for the next caller to find, then 503.
            retry = _discard_timed_out_add(target)
        if retry.returncode != 0 and not target.exists():
            raise _unavailable(
                "catalog_worktree_add_failed", cause=add_cause,
            )


def _verified_worktree(bare: Path, target: Path, commit: str, digest: str) -> None:
    """Block until `target` holds exactly `commit` with a matching registry.

    BOTH checks live inside the retry loop on purpose. A caller that reads a
    worktree another worker is still building sees torn state -- HEAD is the
    null OID for part of the build, and registry.json is incomplete for longer
    still, because git sets HEAD to the real commit BEFORE the checkout has
    finished writing files. Checking either one after the loop, as this code
    used to, turns a transient read into a terminal 503 and lets a race
    masquerade as tampering.

    Retrying is safe for the tamper case too: a tampered registry simply fails
    every attempt and still raises `effective_catalog_digest_mismatch`.
    """
    diagnostic_code = "catalog_worktree_verification_failed"
    diagnostic_cause = None
    observed = ""
    for attempt in range(_MATERIALIZE_ATTEMPTS):
        # Attempt 0 fast-paths a settled worktree without taking the lock.
        # Every later attempt goes through it, so a caller that arrived mid-add
        # blocks until the builder finishes instead of re-reading torn state.
        if attempt or not target.exists():
            _materialize_worktree(bare, target, commit)
        diagnostic_cause = None
        try:
            probe = subprocess.run(
                ["git", *_git_trust(target), "-C", str(target), "rev-parse", "HEAD"],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10,
            )
            if probe.returncode != 0:
                diagnostic_code = "catalog_head_probe_failed"
            else:
                observed = probe.stdout.strip()
                if observed == _NULL_OID:
                    diagnostic_code = "catalog_head_pending"
                elif observed != commit:
                    diagnostic_code = "catalog_commit_mismatch"
                elif hashlib.sha256(
                    (target / "registry.json").read_bytes()
                ).hexdigest() != digest:
                    diagnostic_code = "catalog_digest_mismatch"
                else:
                    return
        except (OSError, subprocess.SubprocessError) as exc:
            diagnostic_code = "catalog_worktree_verification_failed"
            diagnostic_cause = exc
        if attempt + 1 < _MATERIALIZE_ATTEMPTS:
            time.sleep(0.05 * (attempt + 1))
    # Settled and still wrong: report which invariant the worktree broke.
    if observed and observed not in (commit, _NULL_OID):
        raise CustomizationServiceError(
            "effective_catalog_commit_mismatch", 503, diagnostic_code=diagnostic_code, cause=diagnostic_cause
        )
    if observed == commit:
        raise CustomizationServiceError(
            "effective_catalog_digest_mismatch", 503, diagnostic_code=diagnostic_code, cause=diagnostic_cause
        )
    raise _unavailable(diagnostic_code, cause=diagnostic_cause)


def effective_catalog_dir(tenant_id: str) -> Path | None:
    """Materialize the durable pin, even after rollout flags are turned off.

    R5/R6 flags control mutation. Once a catalog is published, its durable pin
    remains runtime authority so a flag change cannot expose mutable ``main``.
    """
    tenant_id = _tenant_id(tenant_id)
    try:
        postgres = customization_store_mode() == "postgres"
        path = database_path()
        if not postgres and _shared_sqlite_path(path):
            if not (
                mode("LEAF_CUSTOMIZATION_R5_MODE") is RolloutMode.OFF
                and mode("LEAF_CUSTOMIZATION_R6_MODE") is RolloutMode.OFF
            ):
                raise CustomizationServiceError(
                    "customization_shared_sqlite_unsupported", 503
                )
            # The deployed shared path cannot be a valid customization
            # authority. Keep the base catalog available while rollout is off
            # without opening or migrating SQLite on EFS.
            return None
        if not postgres and not path.exists():
            if enabled(5, tenant_id) or enabled(6, tenant_id):
                raise CustomizationServiceError(
                    "effective_catalog_authority_unavailable", 503
                )
            return None
        if not postgres and _shared_sqlite_path(path):
            if enabled(5, tenant_id) or enabled(6, tenant_id):
                raise CustomizationServiceError(
                    "customization_shared_sqlite_unsupported", 503
                )
            # An unsupported shared SQLite file is never durable authority.
            # Dark rollout must keep the legacy catalog path usable without
            # opening that file during health checks or normal requests.
            return None
        service = CustomizationService.configured()
        pin = service.store.get_effective_catalog(tenant_id=tenant_id)
        bare = _bare_repo(tenant_id)
        registry = _git_blob(bare, f"{pin.catalog_commit}:registry.json")
        if hashlib.sha256(registry).hexdigest() != pin.catalog_digest:
            raise CustomizationServiceError("effective_catalog_digest_mismatch", 503)
        root = Path(
            os.environ.get("LEAF_EFFECTIVE_TENANTS_DIR", "").strip()
            or os.environ.get(
                "LEAF_CUSTOMIZATION_WORKTREES",
                str(database_path().parent / "customization-worktrees"),
            )
        )
        root.mkdir(parents=True, exist_ok=True)
        target = root / tenant_id / pin.catalog_commit
        resolved_root = root.resolve(strict=True)
        if target.is_symlink():
            raise _unavailable("catalog_symlink_rejected")
        if not _path_within(target, resolved_root):
            raise _unavailable("catalog_containment_rejected")
        _verified_worktree(bare, target, pin.catalog_commit, pin.catalog_digest)
        return target
    except ChangeSetNotFoundError:
        if enabled(5, tenant_id) or enabled(6, tenant_id):
            raise _unavailable("catalog_pin_missing")
        return None
    except CustomizationServiceError:
        raise
    except (OSError, sqlite3.DatabaseError, subprocess.SubprocessError) as exc:
        raise _unavailable("catalog_directory_failed", cause=exc) from exc


def load_authoritative_tenant_tools(tenant_id: str) -> list[dict[str, Any]] | None:
    """Join one complete durable generation; None means legacy resolution.

    Materialization may itself observe a newer pin. Never combine its rows with
    the snapshot captured before it: reread full authority even on a failed attempt.
    """
    tenant_id = _tenant_id(tenant_id)
    try:
        projection = effective_catalog_pin(tenant_id)
    except CustomizationServiceError as exc:
        if exc.code == "effective_catalog_unavailable":
            raise CustomizationServiceError("record_fields_read_failed", 503) from exc
        raise
    if projection is None:
        return None
    service = CustomizationService.configured()
    for attempt in range(2):
        pin = service._record_fields_pin(tenant_id)
        if pin is None:
            if attempt == 0:
                # The durable row is the authority; the projection above only applied
                # the rollout and path guards. No row means no authoritative pin, so
                # resolution stays legacy (which still materializes through
                # effective_catalog_dir and never falls back to mutable main).
                return None
            raise _unavailable("catalog_authority_disappeared")
        failure = None
        joined = None
        try:
            root = effective_catalog_dir(tenant_id)
            change = service._record_fields_change(tenant_id, pin.change_set_id)
            if (not service._pin_is_change(pin, change)
                    or change.state not in {ChangeState.PUBLISHED, ChangeState.ROLLED_BACK}):
                raise CustomizationServiceError("record_fields_invalid", 503)
            raw = (root / "registry.json").read_bytes() if root is not None else b""
            if hashlib.sha256(raw).hexdigest() != pin.catalog_digest:
                raise CustomizationServiceError("effective_catalog_digest_mismatch", 503)
            rows = service._record_fields_rows(change, pin.catalog_commit, pin.catalog_digest)
            if json.loads(raw).get("tools") != list(rows.values()):
                raise CustomizationServiceError("record_fields_invalid", 503)
            snapshot = service._verified_record_fields(change, set())
            bindings = parse_catalog_record_fields_json(snapshot)["tools"] if snapshot is not None else {}
            joined = [dict(row) for row in rows.values()]
            for row in joined:
                binding = bindings.get(row["name"])
                if binding is not None:
                    row["graph_input"] = binding["graph_input"]
        except CustomizationServiceError as exc:
            if isinstance(exc.__cause__, (sqlite3.DatabaseError, PostgresError)):
                failure = CustomizationServiceError("record_fields_read_failed", 503)
            else:
                failure = exc
        except ToolRecordFieldError as exc:
            failure = CustomizationServiceError("record_fields_invalid", 503)
        except (sqlite3.DatabaseError, PostgresError, OSError, RuntimeError) as exc:
            failure = CustomizationServiceError("record_fields_read_failed", 503)
        except (ValueError, TypeError, KeyError, RecursionError) as exc:
            failure = CustomizationServiceError("record_fields_invalid", 503)
        if service._pin_identity(service._record_fields_pin(tenant_id)) != service._pin_identity(pin):
            if attempt == 0:
                continue
            raise _unavailable("catalog_authority_changed")
        if failure is not None:
            raise failure
        return joined
    raise _unavailable("catalog_authority_unavailable")


def effective_catalog_pin(tenant_id: str) -> dict[str, str] | None:
    """Return the durable effective catalog generation without materializing it."""
    tenant_id = _tenant_id(tenant_id)
    postgres = customization_store_mode() == "postgres"
    path = database_path()
    if not postgres and _shared_sqlite_path(path):
        if (
            mode("LEAF_CUSTOMIZATION_R5_MODE") is RolloutMode.OFF
            and mode("LEAF_CUSTOMIZATION_R6_MODE") is RolloutMode.OFF
        ):
            # Match effective_catalog_dir: an unsupported shared SQLite file
            # cannot be runtime authority, but dark rollout keeps the base
            # catalog available without opening that file.
            return None
        raise CustomizationServiceError(
            "customization_shared_sqlite_unsupported", 503
        )
    if not postgres and not path.exists():
        if enabled(5, tenant_id) or enabled(6, tenant_id):
            raise CustomizationServiceError(
                "effective_catalog_authority_unavailable", 503
            )
        return None
    try:
        pin = CustomizationService.configured().store.get_effective_catalog(
            tenant_id=tenant_id
        )
    except ChangeSetNotFoundError:
        return None
    except CustomizationServiceError:
        raise
    except (OSError, sqlite3.DatabaseError, PostgresError, RuntimeError) as exc:
        raise _unavailable("catalog_pin_lookup_failed", cause=exc) from exc
    return {
        "catalog_commit": pin.catalog_commit,
        "effective_catalog_digest": pin.catalog_digest,
    }
