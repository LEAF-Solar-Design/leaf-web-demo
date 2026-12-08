"""Run-scoped single-writer lease for an assistant drawing write.

WHY. Under the PostgreSQL drawing authority a version is published only under a
live checkout (``da/store.py authorize_checkout`` / ``_pg_put``). A browser
caller proves its checkout with the opaque ``X-Checkout-Capability`` it holds in
memory. The assistant reaches ``POST /api/run`` over the harness back-edge and
never holds that capability, so every assistant ``drawing.write`` run on a
standalone drawing was refused with "an active checkout is required to publish
a version", which the harness reported as "job dispatch was not accepted".

WHAT. The same acquire -> write -> release discipline the CAD save path uses
when the session holds no checkout (``web/src/App.jsx`` cad-edit-save): the app
takes a lease for exactly this run, the job publishes under that lease's own
(holder, fence), and the terminal callback releases that exact generation.

WHAT IT NEVER DOES.
  * Take over a live lease. ``strict_owner=True`` with no expected fence refuses
    any active checkout, the user's own included, so the single-writer rule is
    unchanged: a drawing someone is editing is refused, never stolen.
  * Mint or return a capability. The (holder, fence) pair stays on the server
    and travels only in the durable job context, like every other run.
  * Outlive the job. The lease TTL is bounded by the job's own maximum run time,
    so a lost terminal callback cannot wedge a drawing longer than that.

The holder label carries a reserved prefix so the terminal release can tell a
run lease from a user's checkout. ``POST /api/drawings/{id}/checkout`` refuses
that prefix, so no caller can label its own lease as a run lease.
"""
from __future__ import annotations

import sys
import uuid
from typing import Any, Dict, Optional, Tuple

HOLDER_PREFIX = "assistant-run:"
# The checkout route's default working lease. A run lease never exceeds it.
_MAX_TTL_S = 3600.0
_TTL_MARGIN_S = 120.0


def is_reserved_holder(holder: Any) -> bool:
    """True for a label only the app may stamp. Fails closed on non-text."""
    return isinstance(holder, str) and holder.startswith(HOLDER_PREFIX)


def ttl_s() -> float:
    """Every delivery attempt plus a margin, capped at the default lease."""
    import jobs

    budget = jobs.job_max_s() * jobs.max_attempts() + _TTL_MARGIN_S
    return float(min(_MAX_TTL_S, max(_TTL_MARGIN_S, budget)))


def acquire(store: Any, backend: Any, tenant_id: str,
            drawing_id: str) -> Optional[Tuple[str, int]]:
    """Take a run lease on an UNLOCKED (or expired) drawing.

    Returns ``(holder, fence)`` or ``None`` when an active checkout exists. Raises
    whatever the store raises for an unreadable manifest; the caller maps it.
    """
    holder = HOLDER_PREFIX + uuid.uuid4().hex[:16]
    fence = store.acquire_checkout_fence(
        backend, str(tenant_id), drawing_id, holder, ttl_s(),
        expected_fence=None, strict_owner=True)
    if type(fence) is not int or fence < 1:
        return None
    return holder, fence


def release(store: Any, backend: Any, tenant_id: str, drawing_id: str,
            holder: str, fence: int) -> bool:
    """Release exactly this run lease generation. Never raises.

    ``expected_fence`` makes the clear land only on the generation this run
    took, so a lease re-acquired by anyone since is left alone.
    """
    if not is_reserved_holder(holder) or type(fence) is not int or fence < 1:
        return False
    try:
        import write_loop

        with write_loop.drawing_mutation_refusal_guard() as refusal:
            if refusal is not None:
                # A cutover drain is in progress. The TTL bounds the lease.
                return False
            return bool(store.release_checkout(
                backend, str(tenant_id), drawing_id,
                holder=holder, expected_fence=fence))
    except Exception as exc:  # noqa: BLE001 - the TTL is the backstop
        print(f"[assistant-run-lease] release skipped for {drawing_id}: "
              f"{type(exc).__name__}", file=sys.stderr, flush=True)
        return False


def release_for_job(tenant_id: Any, params: Any, execution: Any) -> bool:
    """Terminal hook: release the run lease a job was submitted under.

    A job that carries any other holder (a user's checkout, the anonymous
    holder, nothing) is left untouched. Never raises: a terminal callback that
    already applied must not turn into an error.
    """
    try:
        if not isinstance(execution, dict) or not isinstance(params, dict):
            return False
        holder = execution.get("checkout_holder")
        fence = execution.get("checkout_fence")
        if not is_reserved_holder(holder) or type(fence) is not int or fence < 1:
            return False
        import store
        import write_loop

        drawing_id = write_loop.target_drawing_id(params)
        backend = write_loop.backend_for_tenant(str(tenant_id), aps_live=False, da=None)
        return release(store, backend, str(tenant_id), drawing_id, holder, fence)
    except Exception as exc:  # noqa: BLE001 - the TTL is the backstop
        print(f"[assistant-run-lease] terminal release skipped: {type(exc).__name__}",
              file=sys.stderr, flush=True)
        return False


def release_for_durable(durable: Optional[Dict[str, Any]]) -> bool:
    """Adapter for a durable job context dict ``{tenant_id, params, execution}``.

    Both job stores hand back that shape (``job_pg_store.durable_context``; the
    SQLite branch builds it under its lock). Never raises.
    """
    if not isinstance(durable, dict):
        return False
    try:
        return release_for_job(durable.get("tenant_id"), durable.get("params"),
                               durable.get("execution"))
    except Exception:  # noqa: BLE001
        return False
