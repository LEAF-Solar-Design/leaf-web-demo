"""Durable worker for queued customization stage requests."""
from __future__ import annotations

import logging
import math
import os
import socket
import threading
import time
import uuid
from typing import Any

import author_quota
from customization_models import ChangeState
from customization_service import (
    CustomizationService, CustomizationServiceError, finish_stage_authority_for_change,
    refund_unstarted_build, StageBaseMismatchError, _bare_repo, _git,
)
from customization_store import SYNC_STAGE_ABANDONED


_LOG = logging.getLogger(__name__)


DEFAULT_LEASE_SECONDS = 30.0
MAX_STAGE_WORKERS = 4
_claim_lock = threading.Lock()
_active_tenants: set[str] = set()


def worker_count() -> int:
    value = os.environ.get("LEAF_CUSTOMIZATION_STAGE_WORKERS", "").strip()
    if not value:
        return 1
    if len(value) == 1 and "1" <= value <= str(MAX_STAGE_WORKERS):
        return int(value)
    return 1


def fair_claims() -> bool:
    """Fair (one live build per tenant, across processes) unless LEAF_CUSTOMIZATION_STAGE_FAIR is exactly 0 after strip; more than one in-process worker always forces fair."""
    return os.environ.get("LEAF_CUSTOMIZATION_STAGE_FAIR", "").strip() != "0" or worker_count() > 1


def queue_log_interval() -> float | None:
    try:
        value = float(os.environ.get("LEAF_CUSTOMIZATION_STAGE_QUEUE_LOG_S", ""))
    except ValueError:
        return None
    return max(10.0, min(value, 3600.0)) if math.isfinite(value) and value > 0 else None


def _queue_log_loop(stop_event: threading.Event, interval: float) -> None:
    while not stop_event.wait(interval):
        try:
            stats = CustomizationService.configured().store.stage_queue_stats()
            # WARNING on purpose: the app sets no root handler and Python's last-resort handler drops INFO; the production metric filters read this exact text (leaf-automation-aws-terraform #3590)
            _LOG.warning(
                "customization_stage_queue depth=%d running=%d oldest_wait_s=%d",
                stats["depth"], stats["running"], stats["oldest_wait_s"],
            )
        except Exception as exc:
            _LOG.warning("customization_stage_queue exception=%s", type(exc).__name__)


def start_workers(stop_event: threading.Event) -> list[threading.Thread]:
    value = os.environ.get("LEAF_CUSTOMIZATION_STAGE_WORKERS", "").strip()
    if value and not (len(value) == 1 and "1" <= value <= str(MAX_STAGE_WORKERS)):
        _LOG.warning("invalid LEAF_CUSTOMIZATION_STAGE_WORKERS")
    threads = []
    for index in range(worker_count()):
        thread = threading.Thread(
            target=serve, kwargs={"stop_event": stop_event}, daemon=True,
            name="customization-stage-worker" + (f"-{index + 1}" if index else ""),
        )
        thread.start()
        threads.append(thread)
    interval = queue_log_interval()
    if interval is not None:
        thread = threading.Thread(
            target=_queue_log_loop, args=(stop_event, interval), daemon=True,
            name="customization-stage-queue-log",
        )
        thread.start()
        threads.append(thread)
    return threads


# The harness tenant-repository lease defaults to 120 seconds. An ambiguous
# transport loss must not create a second author session while that lease can
# still be live, so every redispatch waits beyond that horizon.
DEFAULT_RETRY_SECONDS = 135.0


def worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4()}"


class StageLeaseGuard:
    def __init__(
        self, store: Any, change: Any, owner: str, lease_seconds: float
    ) -> None:
        self.store = store
        self.change = change
        self.owner = owner
        self.lease_seconds = lease_seconds
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.thread = threading.Thread(
            target=self._renew,
            name=f"customization-stage-lease-{change.change_set_id}",
            daemon=True,
        )

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.stop.set()
        self.thread.join(timeout=max(self.lease_seconds / 3.0, 0.1) + 1.0)

    def _renew(self) -> None:
        interval = max(min(self.lease_seconds / 3.0, 10.0), 0.05)
        while not self.stop.wait(interval):
            try:
                if not self.store.heartbeat_stage(
                    tenant_id=self.change.tenant_id,
                    change_set_id=self.change.change_set_id,
                    owner=self.owner,
                    lease_seconds=self.lease_seconds,
                ):
                    self.lost.set()
                    return
            except Exception:  # noqa: BLE001 - loss of custody fails closed
                self.lost.set()
                return


def run_once(
    owner: str, *, service: CustomizationService | None = None,
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
) -> bool:
    service = service or CustomizationService.configured()
    if not fair_claims():
        change = service.store.claim_stage(owner=owner, lease_seconds=lease_seconds)
        if change is None:
            return False
        return _run_claimed(service, change, owner, lease_seconds)
    with _claim_lock:
        change = service.store.claim_stage(
            owner=owner, lease_seconds=lease_seconds, fair=True,
            exclude_tenants=tuple(sorted(_active_tenants)),
        )
        if change is not None:
            _active_tenants.add(change.tenant_id)
    if change is None:
        return False
    try:
        return _run_claimed(service, change, owner, lease_seconds)
    finally:
        with _claim_lock:
            _active_tenants.remove(change.tenant_id)


# Harness contention codes: another job holds the tenant repository. The row is
# deferred like a transport loss, never failed, so a duplicate can never fail a build.
_DEFER_CODES = frozenset({"customization_harness_unavailable", "customization_tenant_repo_busy"})


def _run_claimed(service: CustomizationService, change: Any, owner: str, lease_seconds: float) -> bool:
    if getattr(change, "stage_error_code", None) == SYNC_STAGE_ABANDONED:
        # A synchronous stage() caller died mid-call (its lease expired). Its turn,
        # budget and credential are gone, so authoring it here would be a second,
        # unbudgeted job: fail the row without calling the harness.
        _LOG.warning("customization_stage_failed: tenant=%s change_set=%s code=%s",
                     change.tenant_id, change.change_set_id, SYNC_STAGE_ABANDONED)
        failed = service.store.fail_stage_claim(
            tenant_id=change.tenant_id, change_set_id=change.change_set_id,
            owner=owner, reason_code=SYNC_STAGE_ABANDONED, retryable=True,
        )
        if failed is not None:
            finish_stage_authority_for_change(failed)
        return True
    guard = StageLeaseGuard(service.store, change, owner, lease_seconds)
    guard.start()
    try:
        try:
            body = service.dispatch_stage(change)
        except StageBaseMismatchError:
            # one fenced base correction for a fixture-backfill main move; never on any other 409
            durable = service.store.get_change_set(
                tenant_id=change.tenant_id, change_set_id=change.change_set_id,
            )
            if durable.state is ChangeState.STAGED or guard.lost.is_set():
                return True
            if (durable.state is not ChangeState.STAGING
                    or durable.stage_lease_owner != owner
                    or durable.stage_attempt != change.stage_attempt
                    or durable.version != change.version
                    or (durable.stage_lease_expires_at or 0) <= int(time.time() * 1000)):
                return True
            if (durable.staged_commit is not None
                    or durable.tool_target not in {None, "studio"}
                    or durable.base_catalog_change_set_id is not None
                    or durable.base_commit != change.base_commit
                    or service.store.stage_base_correction_used(
                        tenant_id=change.tenant_id, change_set_id=change.change_set_id)):
                raise
            try:
                base = _git(_bare_repo(change.tenant_id), "rev-parse", "refs/heads/main")
                corrected = service.store.rebase_unstaged_claim(change, owner=owner, base_commit=base)
            except Exception:
                raise StageBaseMismatchError() from None
            if corrected is None:
                winner = service.store.get_change_set(
                    tenant_id=change.tenant_id, change_set_id=change.change_set_id,
                )
                if (guard.lost.is_set() or winner.state is not ChangeState.STAGING
                        or winner.stage_lease_owner != owner
                        or winner.stage_attempt != change.stage_attempt
                        or winner.version != change.version
                        or (winner.stage_lease_expires_at or 0) <= int(time.time() * 1000)):
                    return True
                raise
            change = service.store.get_change_set(
                tenant_id=change.tenant_id, change_set_id=change.change_set_id,
            )
            if (guard.lost.is_set() or change.state is not ChangeState.STAGING
                    or change.staged_commit is not None or change.stage_lease_owner != owner
                    or change.stage_attempt != corrected.stage_attempt
                    or change.version != corrected.version or change.base_commit != corrected.base_commit
                    or (change.stage_lease_expires_at or 0) <= int(time.time() * 1000)):
                return True
            body = service.dispatch_stage(change)
        guard.close()
        durable = service.store.get_change_set(
            tenant_id=change.tenant_id, change_set_id=change.change_set_id
        )
        if durable.state is ChangeState.STAGED:
            return True
        if guard.lost.is_set():
            return True
        service.reconcile_stage_worker(
            change, body, lease_owner=owner,
            lease_attempt=change.stage_attempt,
        )
    except CustomizationServiceError as exc:
        guard.close()
        durable = service.store.get_change_set(
            tenant_id=change.tenant_id, change_set_id=change.change_set_id
        )
        if durable.state is ChangeState.STAGED:
            return True
        if exc.code in _DEFER_CODES:
            if change.stage_attempt >= 3:
                _LOG.warning(
                    "customization_stage_failed: tenant=%s change_set=%s "
                    "code=%s attempts=%s",
                    change.tenant_id, change.change_set_id, exc.code,
                    change.stage_attempt,
                )
                service.store.fail_stage_claim(
                    tenant_id=change.tenant_id,
                    change_set_id=change.change_set_id,
                    owner=owner,
                    reason_code=exc.code,
                    retryable=True,
                )
            else:
                service.store.defer_stage_claim(
                    tenant_id=change.tenant_id,
                    change_set_id=change.change_set_id,
                    owner=owner,
                    reason_code=exc.code,
                    delay_seconds=DEFAULT_RETRY_SECONDS,
                )
        else:
            # Any other refusal is terminal for this change set NOW — most
            # importantly a harness-reported authoring-job failure, whose
            # reason string rides along so stage status can answer WHY.
            reason_message = getattr(exc, "harness_reason", None)
            _LOG.warning(
                "customization_stage_failed: tenant=%s change_set=%s code=%s "
                "reason=%s",
                change.tenant_id, change.change_set_id, exc.code,
                reason_message or "-",
            )
            refund_unstarted = (
                author_quota.refund_enabled()
                and getattr(exc, "harness_not_called", False)
                and change.stage_attempt == 1
                and exc.code != "stage_grant_exhausted"
            )
            failed = service.store.fail_stage_claim(
                tenant_id=change.tenant_id,
                change_set_id=change.change_set_id,
                owner=owner,
                reason_code=exc.code,
                retryable=(refund_unstarted and exc.code == "stage_authority_invalid")
                or exc.status_code >= 500
                or exc.code in {"stage_grant_expired", "stage_grant_exhausted", "stage_grant_unavailable"},
                reason_message=reason_message,
            )
            if refund_unstarted and failed is not None:
                refund_unstarted_build(change.tenant_id, change.change_set_id, log=_LOG)
        return True
    except Exception:
        guard.close()
        service.store.defer_stage_claim(
            tenant_id=change.tenant_id,
            change_set_id=change.change_set_id,
            owner=owner,
            reason_code="customization_stage_worker_failed",
            delay_seconds=DEFAULT_RETRY_SECONDS,
        )
        return True
    finally:
        guard.close()
        try:
            terminal = service.store.get_change_set(
                tenant_id=change.tenant_id, change_set_id=change.change_set_id,
            )
            finish_stage_authority_for_change(terminal)
        except Exception as exc:
            _LOG.warning("stage_authority_cleanup_read_failed: exception=%s", type(exc).__name__)
    service.store.complete_stage_claim(
        tenant_id=change.tenant_id,
        change_set_id=change.change_set_id,
        owner=owner,
    )
    return True


def serve(
    *, poll_seconds: float = 1.0, lease_seconds: float = DEFAULT_LEASE_SECONDS,
    stop_event: threading.Event | None = None,
) -> None:
    owner = worker_id()
    stop = stop_event or threading.Event()
    while not stop.is_set():
        try:
            claimed = run_once(owner, lease_seconds=lease_seconds)
        except Exception:  # noqa: BLE001 - transient store outage; retry boundedly
            stop.wait(max(poll_seconds, 0.05))
            continue
        if not claimed:
            stop.wait(max(poll_seconds, 0.05))


def main() -> None:
    serve(
        poll_seconds=float(os.environ.get("LEAF_CUSTOMIZATION_STAGE_POLL_S", "1")),
        lease_seconds=float(os.environ.get(
            "LEAF_CUSTOMIZATION_STAGE_LEASE_S", str(DEFAULT_LEASE_SECONDS)
        )),
    )


if __name__ == "__main__":
    main()
