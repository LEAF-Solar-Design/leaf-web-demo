"""
App-side thin client for the APS broker (CONTRACT-ADDENDUM section 8).

This is the ONLY way the app/jobs process reaches APS-capable execution: an
HTTP call to the broker process. No da.* import, no APS credential, ever.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from typing import Any, Dict, Optional

import requests

UNAVAILABLE_GATEWAY_KEY = "sk-or-unavailable"
_gateway_errors_seen: set[type[Exception]] = set()
_gateway_errors_lock = threading.Lock()


def broker_url() -> str:
    return os.environ.get("BROKER_URL", "http://127.0.0.1:8140").rstrip("/")


def broker_headers() -> Dict[str, str]:
    """F4 caller-auth: the header the app→broker senders MUST attach. Sends
    ``X-Broker-Secret`` from ``LEAF_BROKER_SECRET`` (the SAME env the broker reads;
    Codex injects the value at deploy). Empty dict when the env is unset (off-live
    demo) so the local demo stays byte-identical to today. EVERY app-side POST to a
    protected ``/broker/*`` route must include these headers (``/broker/run`` here;
    the extract sender in ``routers/session.py`` and the disable/enable proxy in
    ``routers/ops.py`` must adopt this helper too — one-line change per site)."""
    secret = os.environ.get("LEAF_BROKER_SECRET", "").strip()
    return {"X-Broker-Secret": secret} if secret else {}


def harness_headers() -> Dict[str, str]:
    """F5 app->harness caller-auth: ``X-Harness-Secret`` from ``LEAF_HARNESS_SECRET``
    (same env the harness reads; Codex injects at deploy). Empty when unset so the
    off-live demo stays byte-identical."""
    secret = os.environ.get("LEAF_HARNESS_SECRET", "").strip()
    return {"X-Harness-Secret": secret} if secret else {}


def openrouter_gateway_headers(org_id: Optional[str]) -> Dict[str, str]:
    """Resolve an org's PKCE-connected OpenRouter key into an ephemeral app->harness header.

    Returns ``{}`` when disabled, no DB is configured, org_id is invalid, or no key is stored.
    A lookup failure sends a sentinel so the harness cannot fall back to a platform key.
    The key is never logged, persisted, or echoed."""
    if not org_id:
        return {}
    try:
        from uuid import UUID
        parsed = UUID(str(org_id).strip())
    except (ValueError, TypeError):
        return {}
    try:
        import platform_link
        if not platform_link._db_configured():
            return {}
        from leaf_platform import studio_openrouter_byok
        if not studio_openrouter_byok.byok_enabled():
            return {}
        with platform_link.platform_db().connection() as conn:
            key = studio_openrouter_byok.decrypt_for_turn(conn, parsed)
    except Exception as exc:  # noqa: BLE001 - fail closed without exposing key material
        error = type(exc)
        with _gateway_errors_lock:
            first = error not in _gateway_errors_seen
            _gateway_errors_seen.add(error)
        if first:
            logging.getLogger(__name__).warning("%s", error.__name__)
        return {"X-Leaf-Gateway-Key": UNAVAILABLE_GATEWAY_KEY}
    return {"X-Leaf-Gateway-Key": key} if key else {}


class BrokerUnreachable(Exception):
    """The broker process could not be reached (connection/timeout)."""

    def __init__(self, *args, reason=None):
        super().__init__(*args)
        self.reason = reason


def aps_verify_via_broker(
    *, tenant_id: str, drawing_id: str, plan_lines: list[str],
    source_version_id: int | str | None = None, change_set_id: str | None = None,
    tool_name: str | None = None, ledger_event_key: str | None = None,
    timeout_s: Optional[float] = None,
) -> tuple[Dict[str, Any], int]:
    try:
        response = requests.post(
            f"{broker_url()}/broker/aps-verify",
            json={"tenant_id": tenant_id, "drawing_id": drawing_id,
                  "source_version_id": source_version_id, "plan_lines": plan_lines,
                  "change_set_id": change_set_id, "tool_name": tool_name,
                  "ledger_event_key": ledger_event_key},
            headers=broker_headers(), timeout=timeout_s or 600,
        )
        return response.json(), response.status_code
    except (requests.ConnectionError, requests.Timeout, ValueError) as exc:
        raise BrokerUnreachable("APS verification broker unavailable") from exc


class BrokerHTTPRejected(BrokerUnreachable):
    """A file-only rejection carrying only a validated HTTP error status."""

    def __init__(self, status_code):
        super().__init__("file-only broker request failed")
        self.status_code = status_code if type(status_code) is int and 100 <= status_code <= 599 else None


class BrokerReceiptRejected(ValueError):
    """The broker returned no acceptable local graph commit receipt."""

    def __init__(self):
        super().__init__("graph commit receipt rejected")


class BrokerReapRejected(Exception):
    """The broker was reached but refused the reap (auth, 5xx, malformed body).

    Distinct from BrokerUnreachable only for readability: both mean the cancel
    did NOT happen, and both must leave the caller's retry queue intact.
    """


def extract_event_key(
    tenant_id: str,
    dwg: str,
    *,
    upload: bool = False,
    attempt: Optional[str] = None,
) -> str:
    """Stable identity for retries of one immutable drawing extraction."""
    if upload and not str(attempt or "").strip():
        raise ValueError("upload extraction event keys require an attempt")
    identity = {
        "tenant_id": str(tenant_id),
        "dwg": str(dwg),
        "upload": bool(upload),
    }
    if upload:
        identity["attempt"] = str(attempt)
    canonical = json.dumps(
        identity,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"extract:{digest}"


def run_via_broker(tenant_id: str, tool: Dict[str, Any], params: Dict[str, Any],
                   dwg: str, aps_live: bool, timeout_s: Optional[float] = None,
                   dwg_version: Optional[int] = None,
                   ledger_event_key: Optional[str] = None,
                   checkout_holder: Optional[str] = None,
                   checkout_fence: Optional[int] = None,
                   job_id: Optional[str] = None,
                   file_only: bool = False,
                   test_source: Optional[str] = None,
                   entity_scope: Optional[Dict[str, Any]] = None, *,
                   integration_context=None, integration_state=None,
                   solve_scope: Optional[Dict[str, Any]] = None,
                   proposal_candidate: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """POST /broker/run -> extended section-3 envelope (ok true OR false).

    ``dwg_version`` (None -> head, unchanged behaviour) pins the run to a specific
    immutable drawing version; carried straight through as an extra JSON field so
    an older broker (that ignores unknown fields) stays compatible. A local graph
    commit must arrive pinned.
    ``ledger_event_key`` is the durable job-execution identity used by a
    PostgreSQL broker to prevent duplicate paid execution across task retries.
    ``checkout_holder``/``checkout_fence`` carry the submitting session's
    single-writer identity so the store refuses a write published under another
    session's checkout. Same compatibility note as ``dwg_version``: an older
    broker ignores the unknown fields — it simply does not enforce the check,
    which is the pre-existing behaviour, not a new hole.
    ``job_id`` (None -> unchanged behaviour) lets the broker correlate this run's
    live WorkItem with the job row, so ``reap_via_broker`` can cancel it when the
    owning browser tab closes. An older broker ignores the unknown field.
    ``file_only`` and ``test_source`` are server-owned completion inputs. Omit
    them for ordinary requests to preserve their existing wire identity.
    """
    from product_capability_availability import is_cloud_proposal, is_local_graph_commit, is_local_graph_read
    if is_cloud_proposal(tool):
        from leaf_cloud_client import validate_params as validate_cloud_params

        validate_cloud_params(params)
        if aps_live or file_only or test_source is not None:
            raise ValueError("cloud proposal requires ordinary broker execution without APS")
    if is_local_graph_commit(tool):
        import write_loop
        import store

        if aps_live or file_only or test_source is not None:
            raise ValueError("local graph commit requires ordinary broker execution without APS")
        if (not job_id or type(dwg_version) is not int or dwg_version < 1
                or not isinstance(checkout_holder, str) or not checkout_holder
                or checkout_holder == store.ANONYMOUS_HOLDER
                or type(checkout_fence) is not int or checkout_fence < 1):
            raise ValueError("local graph commit requires a job, a pinned version and a checkout")
        if params.get("drawing_id") != dwg:
            raise ValueError("local graph commit drawing id must equal the drawing")
    if is_local_graph_read(tool):
        if aps_live or file_only or test_source is not None:
            raise ValueError("local graph read requires ordinary broker execution without APS")
        if not job_id or type(dwg_version) is not int or dwg_version < 1:
            raise ValueError("local graph read requires a job and a pinned version")
        if params.get("drawing_id") != dwg:
            raise ValueError("local graph read drawing id must equal the drawing")
    payload = {"tenant_id": tenant_id, "tool": tool, "params": params,
                  "dwg": dwg, "aps_live": bool(aps_live), "dwg_version": dwg_version,
                  "ledger_event_key": ledger_event_key,
                  "checkout_holder": checkout_holder,
                  "checkout_fence": checkout_fence,
                  "job_id": job_id}
    if integration_context is not None:
        payload["integration_context"] = integration_context
        if integration_state is not None:
            payload["integration_state"] = integration_state
    if file_only:
        payload["file_only"] = True
    if test_source is not None:
        payload["test_source"] = test_source
    if entity_scope is not None:
        payload["entity_scope"] = entity_scope
    if solve_scope is not None:
        payload["solve_scope"] = solve_scope
    if proposal_candidate is not None:
        payload["proposal_candidate"] = proposal_candidate
    try:
        resp = requests.post(
            f"{broker_url()}/broker/run",
            json=payload,
            headers=broker_headers(),
            timeout=timeout_s or 600,
        )
        if file_only:
            status = resp.status_code
            if type(status) is not int or not 200 <= status < 300:
                raise BrokerHTTPRejected(status)
        if is_local_graph_commit(tool):
            status = getattr(resp, "status_code", None)
            body = resp.json()
            if not isinstance(body, dict):
                raise BrokerReceiptRejected()
            ok = body.get("ok")
            if ok is True:
                result = body.get("result")
                if (type(status) is not int or not 200 <= status <= 299
                        or not isinstance(result, dict)
                        or result.get("schema_version") not in (
                            "leaf.solar-graph-commit.v1", "leaf.solar-graph-seed.v1")
                        or result.get("adapter") != "local-graph-commit"
                        or result.get("tenant_id") != tenant_id or result.get("job_id") != job_id
                        or result.get("tool") != tool["name"]
                        or not isinstance(result.get("new_version"), dict)
                        or result["new_version"].get("parent") != dwg_version):
                    raise BrokerReceiptRejected()
            elif ok is not False:
                raise BrokerReceiptRejected()
            return body
        if is_local_graph_read(tool):
            status = getattr(resp, "status_code", None)
            body = resp.json()
            if not isinstance(body, dict):
                raise BrokerReceiptRejected()
            ok = body.get("ok")
            if ok is True:
                result = body.get("result")
                if (type(status) is not int or not 200 <= status <= 299
                        or not isinstance(result, dict)
                        or result.get("schema_version") != "leaf.solar-graph-read.v1"
                        or result.get("adapter") != "local-graph-read"
                        or result.get("tenant_id") != tenant_id or result.get("job_id") != job_id
                        or result.get("tool") != tool["name"]
                        or type(result.get("source_version")) is not int
                        or result["source_version"] != dwg_version
                        or not isinstance(result.get("output"), dict)
                        or not isinstance(result.get("output_sha256"), str)
                        or re.fullmatch(r"[0-9a-f]{64}", result["output_sha256"]) is None):
                    raise BrokerReceiptRejected()
            elif ok is not False:
                raise BrokerReceiptRejected()
            return body
        body = resp.json()
        if integration_context is not None and (type(body) is not dict
                or (body.get("status") == "approval_required") != (resp.status_code == 202)):
            raise BrokerReceiptRejected()
        if (tool.get("name") == "count-modules"
                and any(params.get(key) is not None for key in ("compare_selections", "rank_windows"))
                and isinstance(body, dict) and body.get("ok") is True):
            from envelopes import ErrorCode, err_envelope

            result = body.get("result")
            # Older comparison results predate the version field and use the v1 layout.
            version = result.get("schema_version", 1) if isinstance(result, dict) else None
            if type(version) is not int or version != 1:
                return err_envelope(ErrorCode.INTERNAL, "Unsupported module comparison schema_version; expected integer 1.",
                                    retryable=False, tool=tool["name"], version=body.get("version"))
        return body
    except (requests.ConnectionError, requests.Timeout) as exc:
        if file_only:
            reason = "timeout" if isinstance(exc, requests.Timeout) else "connect"
            raise BrokerUnreachable("file-only broker request unavailable", reason=reason) from None
        if integration_context is not None:
            raise BrokerUnreachable("integration broker unavailable") from None
        raise BrokerUnreachable(f"broker at {broker_url()} unreachable: {exc}") from exc
    except ValueError as exc:  # non-JSON body
        if integration_context is not None:
            raise BrokerReceiptRejected() from None
        if is_local_graph_read(tool):
            raise BrokerReceiptRejected() from None
        if is_local_graph_commit(tool):
            raise BrokerReceiptRejected() from None
        if file_only:
            raise BrokerUnreachable("file-only broker response invalid", reason="nonjson") from None
        raise BrokerUnreachable(f"broker at {broker_url()} returned non-JSON: {exc}") from exc


def run_plan_via_broker(tenant_id: str, plan: Dict[str, Any], dwg: str,
                        timeout_s: Optional[float] = None,
                        dwg_version: Optional[int] = None,
                        ledger_event_key: Optional[str] = None,
                        checkout_holder: Optional[str] = None,
                        checkout_fence: Optional[int] = None,
                        job_id: Optional[str] = None,
                        entity_scope: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """POST a durable browser plan to the server-owned live-write endpoint."""
    payload = {"tenant_id": tenant_id, "plan": plan, "dwg": dwg,
               "dwg_version": dwg_version, "ledger_event_key": ledger_event_key,
               "checkout_holder": checkout_holder, "checkout_fence": checkout_fence,
               "job_id": job_id}
    if entity_scope is not None:
        payload["entity_scope"] = entity_scope
    try:
        resp = requests.post(
            f"{broker_url()}/broker/run-plan",
            json=payload,
            headers=broker_headers(),
            timeout=timeout_s or 600,
        )
        return resp.json()
    except (requests.ConnectionError, requests.Timeout) as exc:
        raise BrokerUnreachable(f"broker at {broker_url()} unreachable: {exc}") from exc
    except ValueError as exc:
        raise BrokerUnreachable(f"broker at {broker_url()} returned non-JSON: {exc}") from exc


def reap_via_broker(records: list, timeout_s: Optional[float] = None) -> Dict[str, Any]:
    """POST /broker/reap -> cancel the orphaned WorkItems named by ``records``.

    Each record is an orphan signal the app side owns: ``job_id``, ``tenant_id``,
    and ``session_closed``/``lease_expires``. The app never knows the APS
    WorkItem id (it holds no credential); the broker resolves it from ``job_id``.
    Whether a LIVE DA cancel is issued stays the broker's decision, gated on
    APS_LIVE + BROKER_REAP_LIVE.

    Raises BrokerUnreachable on transport failure, like run_via_broker. Callers
    reaping on the tab-close path must treat that as non-fatal: the local job row
    is already terminal, and failing to cancel remote compute must not un-finish
    it.
    """
    try:
        resp = requests.post(
            f"{broker_url()}/broker/reap",
            json={"records": records},
            headers=broker_headers(),
            timeout=timeout_s or 30,
        )
    except (requests.ConnectionError, requests.Timeout) as exc:
        raise BrokerUnreachable(f"broker at {broker_url()} unreachable: {exc}") from exc
    # A 401/500/503 still carries a JSON body. Returning it would report a
    # cancel that never happened, and the caller would drop the job from its
    # retry queue while APS keeps billing.
    if resp.status_code != 200:
        raise BrokerReapRejected(
            f"broker at {broker_url()} refused the reap: HTTP {resp.status_code}")
    try:
        body = resp.json()
    except ValueError as exc:  # non-JSON body
        raise BrokerUnreachable(f"broker at {broker_url()} returned non-JSON: {exc}") from exc
    if not isinstance(body, dict) or body.get("ok") is not True:
        raise BrokerReapRejected(f"broker at {broker_url()} returned a non-ok reap body")
    return body
