"""An assistant run of an authored drawing.write tool on a standalone drawing.

Reproduces the 12-07 Studio failure: a published authored tool that changes the
drawing ("giraffe-panel-sculpture" on the default drawing "demo") was refused at
POST /api/run whenever the assistant ran it, and the harness reported only "job
dispatch was not accepted". The assistant reaches /api/run over the back-edge
and never holds the browser's checkout capability, so the PostgreSQL drawing
authority refused it with "an active checkout is required to publish a version".

The fix takes a run-scoped lease for exactly that run (the CAD save path's
acquire -> write -> release discipline), refuses when anyone holds a live
checkout, and releases the exact lease generation at the job's terminal outcome.
"""
from __future__ import annotations

import json
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import assistant_run_lease  # noqa: E402
import jobs  # noqa: E402
from routers import drawings as drawings_router  # noqa: E402
from routers import jobs as jobs_router  # noqa: E402

AUTHORED_WRITE_TOOL = {
    "name": "giraffe-panel-sculpture",
    "version": "1.0.0",
    "description": "Move panel polylines on layer Panels into a giraffe.",
    "capabilities": ["drawing.write"],
    "entry": "tools/giraffe-panel-sculpture/tool.py",
    "params": {"type": "object", "properties": {}},
}
COMMIT = "a" * 40
CATALOG = "b" * 64
ANONYMOUS = "__anonymous__"
SESSION = "11111111-1111-4111-8111-111111111111"
TURN = "22222222-2222-4222-8222-222222222222"


class _CheckoutDenied(Exception):
    pass


class FakeDrawingStore:
    """The PostgreSQL authority's checkout rules over one drawing, in memory."""

    ANONYMOUS_HOLDER = ANONYMOUS
    CheckoutDenied = _CheckoutDenied

    def __init__(self, held_by=None):
        self.checkout = None
        self.next_fence = 4
        self.released = []
        if held_by is not None:
            self.checkout = {"holder": held_by, "fence": 3}

    def authority_mode(self):
        return "postgres"

    def acquire_checkout_fence(self, backend, tenant, drawing, holder, ttl_s, *,
                               expected_fence=None, strict_owner=False):
        assert strict_owner is True and expected_fence is None
        assert 0 < ttl_s <= 3600
        if self.checkout is not None:
            return None
        self.next_fence += 1
        self.checkout = {"holder": holder, "fence": self.next_fence, "drawing": drawing}
        return self.next_fence

    def authorize_checkout(self, backend, tenant, drawing, holder, fence):
        if self.checkout is None:
            raise ValueError("an active checkout is required to publish a version")
        if (holder, fence) != (self.checkout["holder"], self.checkout["fence"]):
            raise _CheckoutDenied(f"drawing is checked out by {self.checkout['holder']!r}")

    def release_checkout(self, backend, tenant, drawing, holder=None, *, expected_fence=None):
        self.released.append((drawing, holder, expected_fence))
        if self.checkout is None or self.checkout["fence"] != expected_fence:
            return False
        self.checkout = None
        return True


def _backedge_tenant():
    return jobs_router.deps.TenantContext(
        "studio-tenant", tier="hosted_pro", subject="auth0|maker", backedge=True)


def _prepare(monkeypatch, store):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setattr(jobs_router.deps, "backedge_run_identity",
                        lambda tenant, *_args: tenant)
    monkeypatch.setattr(jobs_router.entity_scope, "resolve_turn_binding",
                        lambda *_args, **_kwargs: None)
    import project_execution_context
    monkeypatch.setattr(project_execution_context, "resolve_turn_binding",
                        lambda *_args, **_kwargs: None)
    monkeypatch.setattr(jobs_router.deps, "find_tool", lambda *_args: AUTHORED_WRITE_TOOL)
    monkeypatch.setattr(jobs_router.entitlements, "resolve_tier", lambda _tenant: "hosted_pro")
    monkeypatch.setattr(jobs_router, "_legacy_drawing_head", lambda *_args: 7)
    monkeypatch.setattr(jobs_router.customization_service, "effective_catalog_pin",
                        lambda _tenant: {"catalog_commit": COMMIT,
                                         "effective_catalog_digest": CATALOG})
    # No X-Checkout-Capability reaches /api/run from the back-edge.
    monkeypatch.setattr(jobs_router, "_checkout_identity",
                        lambda *_args: (ANONYMOUS, None))
    monkeypatch.setattr(jobs_router, "_store", lambda: store)
    monkeypatch.setattr(jobs_router.write_loop, "backend_for_tenant",
                        lambda *_args, **_kwargs: "backend")

    @contextmanager
    def admitted():
        yield None

    monkeypatch.setattr(jobs_router.write_loop, "drawing_mutation_refusal_guard", admitted)
    submitted = []
    monkeypatch.setattr(jobs_router.jobs, "submit_job",
                        lambda *args, **kwargs: submitted.append((args, kwargs)) or "job-giraffe")
    return submitted


def _assistant_request(**changes):
    """Exactly what the harness sends for the approved run on drawing "demo"."""
    digest = jobs_router.deps.catalog_tool_digest(AUTHORED_WRITE_TOOL)
    values = {
        "tool": AUTHORED_WRITE_TOOL["name"],
        "params": {"drawing_id": "demo"},
        "dwg": "demo",
        "dwg_version": 7,
        "expected_drawing_head": 7,
        "catalog_digest": digest,
        "tool_manifest_sha256": digest,
        "catalog_commit": COMMIT,
        "effective_catalog_digest": CATALOG,
    }
    values.update(changes)
    return jobs_router.RunRequest(**values)


def _run(req, *, tenant=None, session=SESSION, turn=TURN, idempotency_key=None):
    return jobs_router.run(
        req, wait=0, persist=0,
        tenant_id=tenant if tenant is not None else _backedge_tenant(),
        x_org_id=None, x_project_id=None, idempotency_key=idempotency_key,
        authorization=None, x_checkout_capability=None,
        authority_session_id=session, authority_turn_id=turn,
        x_xbench_solver_fault=None, prefer=None)


def test_assistant_authored_write_on_unlocked_standalone_drawing_is_dispatched(monkeypatch):
    store = FakeDrawingStore()
    submitted = _prepare(monkeypatch, store)

    response = _run(_assistant_request())

    assert response.status_code == 202, response.body
    assert json.loads(response.body)["job_id"] == "job-giraffe"
    (args, kwargs), = submitted
    holder, fence = kwargs["checkout_holder"], kwargs["checkout_fence"]
    assert holder.startswith(assistant_run_lease.HOLDER_PREFIX)
    assert fence == 5
    # The job publishes under the lease the app took for exactly this run.
    assert store.checkout == {"holder": holder, "fence": fence, "drawing": "demo"}
    assert kwargs["dwg_version"] == 7


def test_assistant_write_never_takes_over_a_live_checkout(monkeypatch):
    store = FakeDrawingStore(held_by="cad-edit-save")
    submitted = _prepare(monkeypatch, store)

    response = _run(_assistant_request())

    assert response.status_code == 409
    body = json.loads(response.body)
    assert body["reason_code"] == "checkout_held"
    assert "checked out" in body["error"]["message"]
    assert submitted == []
    assert store.checkout == {"holder": "cad-edit-save", "fence": 3}


def test_lease_is_released_when_submission_fails(monkeypatch):
    store = FakeDrawingStore()
    _prepare(monkeypatch, store)

    def refuse(*_args, **_kwargs):
        raise jobs_router.jobs.TenantInflightCapExceeded("studio-tenant", 2, 2)

    monkeypatch.setattr(jobs_router.jobs, "submit_job", refuse)

    response = _run(_assistant_request())

    assert response.status_code == 429
    assert store.checkout is None
    assert store.released and store.released[0][1].startswith(assistant_run_lease.HOLDER_PREFIX)


@pytest.mark.parametrize("variant", ["direct_caller", "idempotent_replay"])
def test_only_a_fresh_conversational_write_gets_a_run_lease(monkeypatch, variant):
    store = FakeDrawingStore()
    submitted = _prepare(monkeypatch, store)

    if variant == "direct_caller":
        response = _run(_assistant_request(), tenant="studio-tenant", session=None, turn=None)
    else:
        response = _run(_assistant_request(), idempotency_key="replay-1")

    assert response.status_code == 400
    assert "active checkout is required" in json.loads(response.body)["error"]["message"]
    assert submitted == []
    assert store.checkout is None


def test_release_for_job_clears_only_the_run_lease_generation(monkeypatch):
    store = FakeDrawingStore()
    holder, fence = assistant_run_lease.acquire(store, "backend", "studio-tenant", "demo")
    monkeypatch.setitem(sys.modules, "store", store)

    @contextmanager
    def admitted():
        yield None

    monkeypatch.setattr(jobs_router.write_loop, "drawing_mutation_refusal_guard", admitted)
    monkeypatch.setattr(jobs_router.write_loop, "backend_for_tenant",
                        lambda *_args, **_kwargs: "backend")

    # A user's own checkout on a job is never released by the terminal hook.
    assert assistant_run_lease.release_for_durable({
        "tenant_id": "studio-tenant", "params": {"drawing_id": "demo"},
        "execution": {"checkout_holder": "cad-edit-save", "checkout_fence": fence}}) is False
    # A stale generation of a run lease does not clear the current one.
    assert assistant_run_lease.release_for_durable({
        "tenant_id": "studio-tenant", "params": {"drawing_id": "demo"},
        "execution": {"checkout_holder": holder, "checkout_fence": fence - 1}}) is False
    assert store.checkout is not None
    assert assistant_run_lease.release_for_durable({
        "tenant_id": "studio-tenant", "params": {"drawing_id": "demo"},
        "execution": {"checkout_holder": holder, "checkout_fence": fence}}) is True
    assert store.checkout is None


@pytest.fixture
def isolated_jobs(monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "DB_PATH", tmp_path / "lease.db")
    monkeypatch.setattr(jobs, "_conn", None)
    monkeypatch.setattr(jobs, "_reaper_started", True)
    monkeypatch.setattr(jobs, "PENDING_REAPS_PATH", tmp_path / "pending_reaps.jsonl")
    monkeypatch.setattr(jobs, "_emit_job_terminal", lambda *a, **k: None)
    yield
    monkeypatch.setattr(jobs, "_conn", None)


def test_terminal_callback_releases_the_run_lease(monkeypatch, isolated_jobs):
    released = []
    monkeypatch.setattr(assistant_run_lease, "release_for_durable",
                        lambda durable: released.append(durable) or True)
    now = time.time()
    conn = jobs._db()
    conn.execute(
        "INSERT INTO jobs (job_id, tenant_id, tool, params_json, dwg, status, progress, "
        "created_at, updated_at, attempt, execution_json) "
        "VALUES ('job-lease', 'studio-tenant', 'giraffe-panel-sculpture', ?, 'demo', "
        "'running', 'running', ?, ?, 1, ?)",
        (json.dumps({"drawing_id": "demo"}), now, now,
         json.dumps({"checkout_holder": "assistant-run:abc", "checkout_fence": 5})))
    conn.commit()

    outcome = jobs.complete_callback(
        "job-lease", "failed", error={"code": "INTERNAL", "message": "boom", "retryable": False})

    assert outcome == "applied"
    assert released == [{
        "tenant_id": "studio-tenant", "params": {"drawing_id": "demo"},
        "execution": {"checkout_holder": "assistant-run:abc", "checkout_fence": 5}}]
    # A duplicate terminal callback releases nothing more.
    jobs.complete_callback(
        "job-lease", "failed", error={"code": "INTERNAL", "message": "boom", "retryable": False})
    assert len(released) == 1


def test_checkout_route_refuses_the_reserved_run_lease_label(monkeypatch):
    monkeypatch.setattr(drawings_router, "_mutation_gate", lambda _surface: None)
    monkeypatch.setattr(drawings_router, "_backend", lambda *_args: "backend")
    monkeypatch.setattr(drawings_router.write_loop, "ensure_demo_drawing",
                        lambda *_args: None)

    response = drawings_router.acquire_checkout_route(
        "demo", drawings_router.CheckoutRequest(holder="assistant-run:mine"),
        tenant_id="studio-tenant", x_checkout_capability=None)

    assert response.status_code == 400
    assert "reserved" in json.loads(response.body)["error"]["message"]
