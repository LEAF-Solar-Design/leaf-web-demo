"""Leased worker integration proofs on independent SQLite/PostgreSQL handles."""
from concurrent.futures import wait as futures_wait
import copy
from datetime import timedelta
import threading
import time
from types import SimpleNamespace
import uuid

import pytest

import emf_metrics
import lab_run_store as store
import lab_worker as worker
from lab_evaluate import RunCancelled, runtime_value
from test_lab_evaluate import case
from test_lab_run_store import authority, lab_prepared_dsns  # noqa: F401 -- shared two-authority fixture


def eventually(predicate, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.002)
    assert predicate(), "worker did not reach expected state"


@pytest.fixture(scope="module")
def _operator_chain_case():
    return case("operator-chain")


@pytest.fixture
def rig(authority, monkeypatch, _operator_chain_case):
    graph, registry = copy.deepcopy(_operator_chain_case)
    projection_registry_for = worker.lab_tool_manifests.registry_for
    monkeypatch.setattr(worker.lab_tool_manifests, "registry_for", lambda tenant: registry)
    monkeypatch.setattr(worker, "lab_surface_enabled", lambda: True)
    prior_pause = store.paused()
    store.set_paused(False, "test", "test")
    metrics = []
    emit = SimpleNamespace(emit_lab_run_terminal=lambda state: metrics.append(("terminal", state)),
                           emit_lab_lease_takeover=lambda: metrics.append(("takeover", 1)),
                           emit_lab_queue_age_max=lambda age: metrics.append(("age", age)))
    artifact = {"graph": graph, "sha256": "a" * 64}
    artifacts = SimpleNamespace(get=lambda *args: artifact)
    env = {"LEAF_BUILD_REVISION": "abc1234", "LEAF_LAB_WORKER_IDLE_CLAIMS": "1"}
    workers = []

    def make(**kwargs):
        instance = worker.LabWorker(artifacts=artifacts, env=env, emit=emit,
                                    worker_id=authority if not workers else authority + "-second", **kwargs)
        workers.append(instance)
        return instance

    def create(run_id="run", build="abc1234"):
        return store.create(authority, "doc", run_id, 1, "a" * 64, worker.OPS_REVISION,
                            "b" * 64, "adapter-1", build)

    yield SimpleNamespace(tenant=authority, graph=graph, registry=registry, artifact=artifact,
                          env=env, metrics=metrics, make=make, create=create,
                          projection_registry_for=projection_registry_for)
    for instance in workers:
        instance.stop()
    # Block on the run futures themselves (bounded at 30 s) instead of 10 ms polling;
    # re-collect after each wait so a future assigned late is still awaited.
    deadline = time.monotonic() + 30
    while True:
        running = {run.future for instance in workers for run in instance._runs.values()
                   if run.future is not None and not run.future.done()}
        if not running:
            break
        _, pending = futures_wait(running, timeout=max(0.0, deadline - time.monotonic()))
        assert not pending, "worker did not reach expected state"
    store.set_paused(prior_pause, "", "test")


def events(rig, run_id="run"):
    return store.list_events(rig.tenant, run_id, after_seq=-1, limit=1000)


def terminal(rig, state="finished", run_id="run"):
    eventually(lambda: store.get(rig.tenant, run_id)["state"] == state)


def test_finishes_values_pins_and_status(rig):
    rig.create()
    instance = rig.make()
    instance.tick()
    terminal(rig)
    eventually(lambda: ("terminal", "finished") in rig.metrics)
    values = [event for event in events(rig) if event["kind"] == "value"]
    assert {event["block_id"] for event in values} == {block["id"] for block in rig.graph["blocks"]}
    assert len(values) == len(rig.graph["blocks"])
    assert all("data" in value for event in values for value in event["payload"].values())
    row = store.get(rig.tenant, "run")
    assert row["claimed_build_revision"] == "abc1234" and row["claimed_color"] == "active"
    assert row["attempt_wall_cap_seconds"] == 600
    status = next(row for row in store.worker_status() if row["worker_id"] == rig.tenant)
    assert status["build_revision"] == "abc1234" and status["color"] == "active"
    assert any(kind == "age" for kind, value in rig.metrics)


def test_successful_run_appends_run_level_finished_event_last(rig):
    rig.create()
    rig.make().tick()
    terminal(rig)
    eventually(lambda: ("terminal", "finished") in rig.metrics)
    rows = events(rig)
    assert rows, "a finished run must have events"
    last = rows[-1]
    assert last["kind"] == "finished" and last["block_id"] is None, rows
    assert last["payload"] == {}
    values = [event for event in rows if event["kind"] == "value"]
    assert values and all(event["seq"] < last["seq"] for event in values)
    assert sum(event["kind"] == "finished" for event in rows) == 1
    assert store.get(rig.tenant, "run")["state"] == "finished"


def test_projected_tool_registry_and_execution(rig, monkeypatch):
    from test_lab_tool_nodes import projected_graph
    projected = projected_graph(monkeypatch)
    tenants = []
    lookups = []
    projection_trusted_for = worker.lab_tool_manifests.trusted_for

    def registry(tenant):
        tenants.append(tenant)
        return rig.projection_registry_for(tenant)

    def trusted_lookup(tenant, block_id, version):
        lookups.append((tenant, block_id, version))
        return projection_trusted_for(tenant, block_id, version)

    monkeypatch.setattr(worker.lab_tool_manifests, "registry_for", registry)
    monkeypatch.setattr(worker.lab_tool_manifests, "trusted_for", trusted_lookup)
    rig.artifact["graph"] = projected.graph
    monkeypatch.setenv("LEAF_LAB_TOOL_NODES", "1")

    class Adapter:
        admissible = staticmethod(worker.lab_tool_nodes.tool_block_admissible)

        def __call__(self, block_id, trusted, manifest, inputs, settings, **kwargs):
            assert trusted == projected.trusted
            return {"outputs": {"result": 7}}

    monkeypatch.setattr(worker.lab_tool_nodes, "ToolNodeAdapter", lambda *args, **kwargs:
                        Adapter())
    rig.create()
    rig.make().tick()
    eventually(lambda: store.get(rig.tenant, "run")["state"] in ("finished", "failed"))
    assert tenants == [str(rig.tenant)]
    assert lookups == [(str(rig.tenant), projected.descriptor.name, projected.descriptor.version)]
    assert store.get(rig.tenant, "run")["state"] == "finished", events(rig)


@pytest.mark.parametrize("mode", ["active", "idle", "disabled", "paused", "rail-off"])
def test_activation_tick_colour_guards_and_five_second_cadence(rig, monkeypatch, mode):
    calls, clock = [], [0.0]
    monkeypatch.setattr(worker.lab_activation, "tick", lambda now: calls.append(now))
    if mode == "idle":
        rig.create(build="other-build")
    elif mode == "disabled":
        rig.env["LEAF_LAB_WORKER_DISABLED"] = "1"
    elif mode == "paused":
        store.set_paused(True, "test", "actor")
    elif mode == "rail-off":
        monkeypatch.setattr(worker, "lab_surface_enabled", lambda: False)
    instance = rig.make(clock=lambda: clock[0], wall=lambda: 1234 + clock[0])
    instance.tick()
    clock[0] = 4.99
    instance.tick()
    clock[0] = 5
    instance.tick()
    assert calls == ([1234, 1239] if mode == "active" else [])


@pytest.mark.parametrize('mode', ['active', 'idle', 'disabled', 'paused', 'rail-off'])
def test_git_tick_colour_guards_and_thirty_second_cadence(rig, monkeypatch, mode):
    calls, clock = [], [0.0]
    monkeypatch.setattr(worker.lab_activation, 'tick', lambda now: None)
    monkeypatch.setattr(worker.lab_artifacts_git, 'background_tick', lambda now: calls.append(now))
    if mode == 'idle':
        rig.create(build='other-build')
    elif mode == 'disabled':
        rig.env['LEAF_LAB_WORKER_DISABLED'] = '1'
    elif mode == 'paused':
        store.set_paused(True, 'test', 'actor')
    elif mode == 'rail-off':
        monkeypatch.setattr(worker, 'lab_surface_enabled', lambda: False)
    instance = rig.make(clock=lambda: clock[0], wall=lambda: 1234 + clock[0])
    instance.tick()
    clock[0] = 29.99
    instance.tick()
    clock[0] = 30
    instance.tick()
    assert calls == ([1234, 1264] if mode == 'active' else [])


def test_activation_run_uses_compute_read_simulate_adapter(rig, monkeypatch):
    monkeypatch.setattr(worker.lab_activation, "holds_run", lambda tenant, run_id: True)
    from test_lab_tool_nodes import tool_graph
    tool = tool_graph(monkeypatch)
    monkeypatch.setenv("LEAF_LAB_TOOL_NODES", "1")
    adapters = []
    def evaluate(graph, registry, *, tool_adapter, **kwargs):
        adapters.append(tool_adapter)
        assert tool_adapter.admissible(tool.trusted)  # SEL-316g: activations admit compute tools.
        from dataclasses import replace
        assert tool_adapter.admissible(replace(tool.trusted, effect="read", execution_class="inline"))
        assert tool_adapter.admissible(replace(tool.trusted, effect="simulate", execution_class="inline", capability="simulate.value"))
    monkeypatch.setattr(worker, "evaluate_graph", evaluate)
    store.create(rig.tenant, "doc", "run", 1, "a" * 64, worker.OPS_REVISION,
                 "b" * 64, "lab-activation.v1", "abc1234")
    rig.make().tick()
    terminal(rig)
    assert len(adapters) == 1 and adapters[0].effects == ("compute", "read", "simulate")


@pytest.mark.parametrize("revision", ["lab-activation.v1", "adapter-1"])
@pytest.mark.parametrize("budget", ["available", "jobs", "sandbox"])
def test_projected_compute_dispatch_uses_shared_adapter_caps(rig, monkeypatch, revision, budget):
    from test_lab_tool_nodes import projected_graph
    projected = projected_graph(monkeypatch)
    rig.tenant = str(uuid.uuid4())
    rig.artifact["graph"] = projected.graph
    monkeypatch.setattr(worker.lab_tool_manifests, "registry_for", rig.projection_registry_for)
    monkeypatch.setattr(worker.lab_activation, "holds_run", lambda tenant, run_id: True)
    monkeypatch.setattr(worker.lab_activation, "tick", lambda now: None)
    monkeypatch.setenv("LEAF_LAB_TOOL_NODES", "1")
    for name in ("LEAF_ENTITLEMENTS_FILE", "LEAF_LAB_TOOL_DAILY_JOBS",
                 "LEAF_LAB_TOOL_DAILY_SANDBOX_S", "LEAF_LAB_TOOL_TIMEOUT_S"):
        monkeypatch.delenv(name, raising=False)
    adapters, calls, ledger_tenants = [], [], []
    real_adapter = worker.lab_tool_nodes.ToolNodeAdapter

    def submit(*args, **kwargs):
        calls.append((args, kwargs))
        return "job"

    def list_jobs(tenant, limit):
        assert tenant == rig.tenant and limit == 200
        return [{"idempotency_key": f"lab:other:{index}:1", "created_at": store._now()}
                for index in range(100)] if budget == "jobs" else []

    def sandbox_seconds(tenant, midnight):
        ledger_tenants.append(tenant)
        return 3600 if budget == "sandbox" else 0

    def adapter(tenant, run_id, **kwargs):
        assert (tenant, run_id) == (rig.tenant, "run")
        if revision == "lab-activation.v1":
            assert kwargs["effects"] == ("compute", "read", "simulate")
        else:
            assert set(kwargs) == {"cancelled"}
        result = real_adapter(tenant, run_id, **kwargs, submit=submit,
                              get_job=lambda job: {"status": "complete", "result": {"result": 7}},
                              list_jobs=list_jobs, sandbox_seconds_today=sandbox_seconds,
                              tier_of=lambda tenant: "hosted_pro")
        adapters.append(result)
        return result

    monkeypatch.setattr(worker.lab_tool_nodes, "ToolNodeAdapter", adapter)
    store.create(rig.tenant, "doc", "run", 1, "a" * 64, worker.OPS_REVISION,
                 "b" * 64, revision, "abc1234")
    instance = rig.make()
    try:
        instance.tick()
        terminal(rig)
        assert len(adapters) == 1
        assert adapters[0].effects == (("compute", "read", "simulate")
                                       if revision == "lab-activation.v1" else ("compute", "read"))
        values = [event for event in events(rig) if event["kind"] == "value"]
        assert len(values) == 1
        if budget == "available":
            assert values[0]["payload"]["result"]["data"] == 7
            assert len(calls) == 1
            args, kwargs = calls[0]
            assert args[0] == rig.tenant
            assert args[1]["lab_execution"] == {"run_id": "run", "block_id": "node", "attempt": 1}
            assert kwargs["org_id"] == rig.tenant
            assert kwargs["idempotency_key"] == "lab:run:node:1"
        else:
            assert not calls
            code = "daily_jobs_exhausted" if budget == "jobs" else "daily_sandbox_exhausted"
            assert values[0]["payload"]["result"]["error"] == {"code": "lab_tool_" + code}
        assert ledger_tenants == ([] if budget == "jobs" else [rig.tenant])
    finally:
        instance.stop()
        eventually(lambda: all(run.future.done() for run in instance._runs.values()))
        def cleanup(sql):
            sql.execute("DELETE FROM lab_run_events WHERE tenant_id=?", (rig.tenant,))
            sql.execute("DELETE FROM lab_runs WHERE tenant_id=?", (rig.tenant,))
        store._run(rig.tenant, cleanup, write=True)


@pytest.mark.parametrize("state", ["paused", "stopped", "expired", "off", "missing", "wrong_run"])
def test_K3_inactive_activation_run_is_cancelled_without_evaluation(rig, monkeypatch, state):
    activation = worker.lab_activation
    aid = "activation-test"
    now = store._now().isoformat()
    def setup(sql):
        if state != "missing":
            sql.execute("INSERT INTO lab_activations (tenant_id,activation_id,doc_id,revision,graph_sha256,"
                        "registry_digest,ops_revision,input_digest,principal,interval_s,state,lease_expires_at,"
                        "next_due_at,in_flight_run_id,created_by,created_at,updated_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (rig.tenant, aid, "doc", 1, "a" * 64, store.registry_digest(), worker.OPS_REVISION,
                         "b" * 64, "tenant:local", 60, "active" if state == "wrong_run" else state,
                         now, now, "other" if state == "wrong_run" else "run", "actor", now, now))
    activation._run(rig.tenant, setup, write=True)
    evaluated = []
    monkeypatch.setattr(worker, "evaluate_graph", lambda *args, **kwargs: evaluated.append(True))
    monkeypatch.setattr(activation, "tick", lambda now: None)
    store.create(rig.tenant, "doc", "run", 1, "a" * 64, worker.OPS_REVISION,
                 "b" * 64, "lab-activation.v1", "abc1234")
    try:
        rig.make().tick()
        terminal(rig, "cancelled")
        assert evaluated == []
        assert events(rig)[-1]["payload"] == {"reason": "activation_inactive"}
    finally:
        activation._run(rig.tenant, lambda sql: sql.execute(
            "DELETE FROM lab_activations WHERE tenant_id=?", (rig.tenant,)), write=True)


@pytest.mark.parametrize("failure", ["cancel_request", "holds_run"])
def test_executing_activation_read_stops_when_cancellation_refresh_loses_hold(rig, monkeypatch, caplog, failure):
    from dataclasses import replace
    from test_lab_tool_nodes import tool_graph
    activation = worker.lab_activation
    tool = tool_graph(monkeypatch)
    read = replace(tool.trusted, effect="read", execution_class="inline")
    monkeypatch.setattr(activation.lab_registry, "lookup", lambda *args: read)
    monkeypatch.setattr(worker.lab_tool_manifests, "registry_for", lambda tenant: tool.registry)
    monkeypatch.setattr(activation, "tick", lambda now: None)
    monkeypatch.setenv("LEAF_LAB_TOOL_NODES", "1")
    rig.artifact["graph"] = tool.graph
    entered = threading.Event()
    release = threading.Event()
    observed = threading.Event()

    class Adapter:
        admissible = staticmethod(worker.lab_tool_nodes.tool_block_admissible)

        def __init__(self, tenant, run_id, *, cancelled, effects):
            # SEL-316g: activation cancellation also covers compute tools.
            assert (tenant, run_id, effects) == (rig.tenant, "run", ("compute", "read", "simulate"))
            self.cancelled = cancelled

        def __call__(self, *args, **kwargs):
            assert not self.cancelled()
            entered.set()
            assert release.wait(30)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if self.cancelled():
                    observed.set()
                    raise RunCancelled()
                time.sleep(0.002)
            raise AssertionError("activation cancellation not observed")

    monkeypatch.setattr(worker.lab_tool_nodes, "ToolNodeAdapter", Adapter)
    now = store._now().isoformat()
    def setup(sql):
        sql.execute("INSERT INTO lab_activations (tenant_id,activation_id,doc_id,revision,graph_sha256,"
                    "registry_digest,ops_revision,input_digest,principal,interval_s,state,lease_expires_at,"
                    "next_due_at,in_flight_run_id,created_by,created_at,updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rig.tenant, "activation-test", "doc", 1, "a" * 64, store.registry_digest(),
                     worker.OPS_REVISION, "b" * 64, "tenant:local", 60, "active", now, now,
                     "run", "actor", now, now))
    activation._run(rig.tenant, setup, write=True)
    store.create(rig.tenant, "doc", "run", 1, "a" * 64, worker.OPS_REVISION,
                 "b" * 64, "lab-activation.v1", "abc1234")
    instance = rig.make()
    try:
        instance.tick()
        assert entered.wait(30)
        assert store.get(rig.tenant, "run")["state"] == "running"
        def unavailable(*args):
            raise RuntimeError("private store failure")
        if failure == "cancel_request":
            monkeypatch.setattr(store, "request_cancel", unavailable)
            assert activation.pause(rig.tenant, "activation-test", "actor")["state"] == "paused"
            assert not store.cancel_requested(rig.tenant, "run")
        else:
            monkeypatch.setattr(activation, "holds_run", unavailable)
        released_at = time.monotonic()
        release.set()
        assert observed.wait(30)
        assert time.monotonic() - released_at < 2
        terminal(rig, "cancelled")
        assert [event["kind"] for event in events(rig)] == ["cancelled"]
        assert events(rig)[-1]["payload"] == {"reason": "activation_inactive"}
        assert "private store failure" not in caplog.text
    finally:
        release.set()
        eventually(lambda: all(run.future.done() for run in instance._runs.values()))
        activation._run(rig.tenant, lambda sql: sql.execute(
            "DELETE FROM lab_activation_transitions WHERE tenant_id=?", (rig.tenant,)), write=True)
        activation._run(rig.tenant, lambda sql: sql.execute(
            "DELETE FROM lab_activations WHERE tenant_id=?", (rig.tenant,)), write=True)


@pytest.mark.parametrize("enabled", [True, False])
def test_tool_node_flag_and_value_event(rig, monkeypatch, enabled):
    from test_lab_tool_nodes import tool_graph
    tool = tool_graph(monkeypatch)
    monkeypatch.setattr(worker.lab_tool_manifests, "registry_for", lambda tenant: tool.registry)
    rig.artifact["graph"] = tool.graph
    monkeypatch.setenv("LEAF_LAB_TOOL_NODES", "1" if enabled else "0")
    calls = []
    class Adapter:
        admissible = staticmethod(worker.lab_tool_nodes.tool_block_admissible)

        def __init__(self, tenant, run_id, *, cancelled):
            assert tenant == rig.tenant and run_id == "run"
            self.cancelled = cancelled

        def __call__(self, block_id, trusted, manifest, inputs, settings, *, deadline_s=None):
            if deadline_s is not None:
                assert isinstance(deadline_s, (int, float)) and deadline_s > 0
            calls.append(block_id)
            return {"outputs": {"result": 7}}

    monkeypatch.setattr(worker.lab_tool_nodes, "ToolNodeAdapter", Adapter)
    rig.create()
    rig.make().tick()
    terminal(rig, "finished" if enabled else "failed")
    if enabled:
        values = [event for event in events(rig) if event["kind"] == "value"]
        assert calls == [tool.graph["blocks"][0]["id"]]
        assert values[0]["payload"]["result"]["data"] == 7
    else:
        assert not calls
        assert "lab_graph_effect_refused" in str(events(rig))


def test_second_connection_cancel_and_stream_under_two_seconds(rig, monkeypatch):
    entered = threading.Event()
    cancellation_observed = threading.Event()
    observed_at = []

    def evaluate(graph, registry, *, cancelled, on_block, **kwargs):
        on_block("first", {"result": runtime_value(7)})
        entered.set()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if cancelled():
                observed_at.append(time.monotonic())
                cancellation_observed.set()
                raise RunCancelled()
            time.sleep(0.002)
        raise AssertionError("cancellation not observed")

    monkeypatch.setattr(worker, "evaluate_graph", evaluate)
    rig.create()
    rig.make().tick()
    assert entered.wait(30)
    # All store calls use fresh database connections: this is the second handle.
    first = events(rig)
    assert first[0]["payload"]["result"]["data"] == 7
    assert store.request_cancel(rig.tenant, "run", "handle-B")
    requested_at = time.monotonic()
    assert cancellation_observed.wait(30)
    # Measure evaluator detection, excluding the later terminal database writes.
    assert observed_at[0] - requested_at < 2
    terminal(rig, "cancelled")
    tail = store.list_events(rig.tenant, "run", after_seq=first[-1]["seq"])
    assert [event["kind"] for event in tail] == ["cancelled"]
    eventually(lambda: ("terminal", "cancelled") in rig.metrics)


def test_takeover_skips_committed_values(rig, monkeypatch):
    rig.create()
    lease = store.claim(rig.tenant, "run", "old-worker", 1, build_revision="abc1234", color="active")
    block_id = rig.graph["blocks"][0]["id"]
    assert store.append_events(rig.tenant, "run", "old-worker", lease["fence"], [
        {"kind": "value", "block_id": block_id, "payload": {"result": {"data": 7}}}])
    later = store._now() + timedelta(seconds=2)
    monkeypatch.setattr(store, "_now", lambda: later)
    rig.make().tick()
    terminal(rig)
    rows = events(rig)
    assert [row["kind"] for row in rows].count("lease_takeover") == 1
    assert len([row for row in rows if row["kind"] == "value" and row["block_id"] == block_id]) == 1
    assert ("takeover", 1) in rig.metrics


@pytest.mark.parametrize("gate", ["rail_off", "worker_disabled", "paused"])
def test_off_suspends_once_stops_renewal_and_resumes_with_takeover(rig, monkeypatch, gate):
    entered = threading.Event()

    def evaluate(graph, registry, *, cancelled, **kwargs):
        entered.set()
        while not cancelled():
            time.sleep(0.002)
        raise RunCancelled()

    original = worker.evaluate_graph
    monkeypatch.setattr(worker, "evaluate_graph", evaluate)
    rig.create()
    instance = rig.make(lease_s=3)
    instance.tick()
    assert entered.wait(2)
    if gate == "rail_off":
        monkeypatch.setattr(worker, "lab_surface_enabled", lambda: False)
    elif gate == "worker_disabled":
        rig.env["LEAF_LAB_WORKER_DISABLED"] = "1"
    else:
        store.set_paused(True, "test", "test")
    instance.tick()
    expiry = store.get(rig.tenant, "run")["lease_expires_at"]
    rig.create("queued")
    instance.tick()
    assert store.get(rig.tenant, "queued")["state"] == "queued"
    rows = [row for row in events(rig) if row["kind"] == "suspended"]
    assert len(rows) == 1 and rows[0]["payload"] == {"reason": gate}
    eventually(lambda: all(run.future.done() for run in instance._runs.values()))
    assert store.get(rig.tenant, "run")["lease_expires_at"] == expiry
    assert store.get(rig.tenant, "run")["state"] == "running"
    monkeypatch.setattr(worker, "lab_surface_enabled", lambda: True)
    rig.env.pop("LEAF_LAB_WORKER_DISABLED", None)
    store.set_paused(False, "", "test")
    monkeypatch.setattr(worker, "evaluate_graph", original)
    later = store._now() + timedelta(seconds=4)
    monkeypatch.setattr(store, "_now", lambda: later)
    instance.tick()
    terminal(rig)
    assert any(row["kind"] == "lease_takeover" for row in events(rig))


def test_idle_requires_explicit_opt_in(rig):
    rig.create(build="def5678")
    rig.env.pop("LEAF_LAB_WORKER_IDLE_CLAIMS")
    instance = rig.make()
    instance.tick()
    assert store.get(rig.tenant, "run")["state"] == "queued"
    assert next(row for row in store.worker_status() if row["worker_id"] == rig.tenant)["color"] == "idle"
    rig.env["LEAF_LAB_WORKER_IDLE_CLAIMS"] = "1"
    instance.tick()
    terminal(rig)
    assert store.get(rig.tenant, "run")["claimed_color"] == "idle"


@pytest.mark.parametrize("reason", ["graph_pin_mismatch", "registry_changed", "lab_graph_host_refused",
                                  "lab_graph_effect_refused", "worker_error"])
def test_refusals_and_run_exception(rig, monkeypatch, reason):
    rig.create()
    if reason == "graph_pin_mismatch":
        rig.artifact["sha256"] = "c" * 64
    elif reason == "registry_changed":
        monkeypatch.setattr(store, "registry_digest", lambda: "changed")
    elif reason in {"lab_graph_host_refused", "lab_graph_effect_refused"}:
        import lab_evaluate
        monkeypatch.setattr(lab_evaluate.lab_registry, "lookup", lambda *args:
                            SimpleNamespace(residency="host" if reason == "lab_graph_host_refused" else "tenant",
                                            effect="pure" if reason == "lab_graph_host_refused" else "write"))
    else:
        def fail(*args, **kwargs):
            raise RuntimeError("secret must not be logged")
        monkeypatch.setattr(worker, "evaluate_graph", fail)
    rig.make().tick()
    terminal(rig, "failed")
    assert events(rig)[-1]["payload"] == {"reason": reason}
    eventually(lambda: ("terminal", "failed") in rig.metrics)


def test_run_cap_uses_injected_clock(rig, monkeypatch):
    rig.create()
    current = [0]
    original = worker.evaluate_graph

    def evaluate(*args, **kwargs):
        current[0] = 601
        return original(*args, **kwargs)

    monkeypatch.setattr(worker, "evaluate_graph", evaluate)
    rig.make(clock=lambda: current[0]).tick()
    terminal(rig, "failed")
    assert events(rig)[-1]["payload"] == {"reason": "run_wall_cap"}
    assert store.get(rig.tenant, "run")["attempt_wall_cap_seconds"] == 600


@pytest.mark.parametrize("read_s", [600, 601])
@pytest.mark.parametrize("mismatch", [None, "graph_pin_mismatch", "registry_changed"])
def test_artifact_read_exhausting_run_cap_skips_evaluation(rig, monkeypatch, read_s, mismatch):
    rig.create()
    if mismatch == "graph_pin_mismatch":
        rig.artifact["sha256"] = "c" * 64
    elif mismatch == "registry_changed":
        monkeypatch.setattr(store, "registry_digest", lambda: "changed")
    current = [100]
    evaluated = []
    instance = rig.make(clock=lambda: current[0])

    def get(*args):
        current[0] += read_s
        return rig.artifact

    monkeypatch.setattr(instance.artifacts, "get", get)
    monkeypatch.setattr(worker, "evaluate_graph", lambda *args, **kwargs: evaluated.append(True))
    instance.tick()
    terminal(rig, "failed")
    assert events(rig)[-1]["payload"] == {"reason": "run_wall_cap"}
    assert evaluated == []


@pytest.mark.parametrize("evaluation_s,state", [(11, "failed"), (9, "finished")])
def test_artifact_read_reduces_evaluation_budget(rig, monkeypatch, evaluation_s, state):
    rig.create()
    current = [100]
    budgets = []
    instance = rig.make(clock=lambda: current[0])

    def get(*args):
        current[0] += 590
        return rig.artifact

    def evaluate(*args, budget, **kwargs):
        budgets.append(budget.run_wall_s)
        current[0] += evaluation_s

    monkeypatch.setattr(instance.artifacts, "get", get)
    monkeypatch.setattr(worker, "evaluate_graph", evaluate)
    instance.tick()
    terminal(rig, state)
    assert budgets == [10]
    if state == "failed":
        assert events(rig)[-1]["payload"] == {"reason": "run_wall_cap"}


def test_at_most_two_concurrent_runs(rig, monkeypatch):
    entered = []
    release = threading.Event()
    lock = threading.Lock()

    def evaluate(*args, cancelled, **kwargs):
        with lock:
            entered.append(threading.get_ident())
        while not release.wait(0.01):
            if cancelled():
                raise RunCancelled()

    monkeypatch.setattr(worker, "evaluate_graph", evaluate)
    for index in range(3):
        rig.create("run-" + str(index))
    instance = rig.make()
    try:
        instance.tick()
        eventually(lambda: len(entered) == 2)
        instance.tick()
        assert len(entered) == 2
        assert store.get(rig.tenant, "run-2")["state"] == "queued"
    finally:
        release.set()
    terminal(rig, run_id="run-0")
    terminal(rig, run_id="run-1")
    eventually(lambda: all(run.future.done() for run in instance._runs.values()))
    instance.tick()
    terminal(rig, run_id="run-2")


def test_lost_custody_stops_all_writes(rig, monkeypatch):
    entered = threading.Event()

    def evaluate(*args, cancelled, on_block, **kwargs):
        entered.set()
        while not cancelled():
            time.sleep(0.01)
        on_block("late", {"result": runtime_value(1)})

    monkeypatch.setattr(worker, "evaluate_graph", evaluate)
    monkeypatch.setattr(store, "heartbeat", lambda *args: False)
    rig.create()
    instance = rig.make(lease_s=0.15)
    instance.tick()
    assert entered.wait(2)
    eventually(lambda: all(run.future.done() for run in instance._runs.values()))
    assert events(rig) == []
    assert store.get(rig.tenant, "run")["state"] == "running"
    assert not any(kind == "terminal" for kind, value in rig.metrics)


def test_stop_suspends_within_two_seconds(rig, monkeypatch):
    entered = threading.Event()

    def evaluate(*args, cancelled, **kwargs):
        entered.set()
        while not cancelled():
            time.sleep(0.002)
        raise RunCancelled()

    monkeypatch.setattr(worker, "evaluate_graph", evaluate)
    rig.create()
    instance = rig.make().start()
    assert entered.wait(30)
    timeout_s = 2.0
    started = time.monotonic()
    instance.stop(timeout_s=timeout_s)
    assert time.monotonic() - started < timeout_s + 0.5
    eventually(lambda: any(row["kind"] == "suspended" for row in events(rig)))
    assert [row["kind"] for row in events(rig)] == ["suspended"]
    assert store.get(rig.tenant, "run")["state"] == "running"


def test_tick_exception_loop_continues_without_message(rig, monkeypatch, caplog):
    instance = rig.make(poll_s=0.01)
    calls = []
    completed = threading.Event()

    def tick():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("secret tick payload")
        completed.set()

    monkeypatch.setattr(instance, "tick", tick)
    instance.start()
    assert completed.wait(2)
    instance.stop()
    assert "RuntimeError" in caplog.text and "secret tick payload" not in caplog.text


@pytest.mark.parametrize("auth,single,mode,disabled,expected", [
    (False, "1", "postgres", "0", False),
    (True, "0", "sqlite", "0", False),
    (True, "1", "sqlite", "0", True),
    (True, "0", "postgres", "0", True),
    (True, "1", "postgres", "1", False),
])
def test_startup_guards(monkeypatch, auth, single, mode, disabled, expected):
    import app as application
    starts = []
    monkeypatch.setattr(application, "_lab_worker", None)
    monkeypatch.setattr(application.deps, "auth_live", lambda: auth)
    monkeypatch.setattr(store, "store_mode", lambda: mode)
    monkeypatch.setenv("LEAF_LAB_WORKER_SQLITE_SINGLE_PROCESS", single)
    monkeypatch.setenv("LEAF_LAB_WORKER_DISABLED", disabled)
    monkeypatch.setattr(worker, "LabWorker", lambda: SimpleNamespace(start=lambda: starts.append(1)))
    application.initialize_lab_worker()
    application.initialize_lab_worker()
    assert len(starts) == int(expected)


def test_startup_exception_is_contained(monkeypatch, capsys):
    import app as application
    monkeypatch.setattr(application, "_lab_worker", None)
    monkeypatch.setattr(application.deps, "auth_live", lambda: True)
    monkeypatch.setenv("LEAF_LAB_WORKER_DISABLED", "0")

    def fail():
        raise RuntimeError("secret startup payload")

    monkeypatch.setattr(store, "store_mode", fail)
    application.initialize_lab_worker()
    output = capsys.readouterr().err
    assert "RuntimeError" in output and "secret startup payload" not in output


def test_lab_emf_single_low_cardinality_dimension_sets(monkeypatch):
    docs = []
    monkeypatch.setattr(emf_metrics, "_DISABLED", False)
    monkeypatch.setattr(emf_metrics, "_write", docs.append)
    monkeypatch.setenv("LEAF_METRICS_ENVIRONMENT", "staging")
    for state in ("finished", "failed", "cancelled", "unbounded-run-id"):
        emf_metrics.emit_lab_run_terminal(state)
    emf_metrics.emit_lab_lease_takeover()
    emf_metrics.emit_lab_queue_age_max(17.5)
    emf_metrics.emit_lab_queue_age_max(float("nan"))
    assert len(docs) == 5
    for doc in docs:
        directives = doc["_aws"]["CloudWatchMetrics"]
        assert len(directives) == 1
        directive = directives[0]
        assert directive["Namespace"] == "Leaf/Platform/APS"
        dimensions = ["environment", "status"] if "LabRunTerminal" in doc else ["environment"]
        assert directive["Dimensions"] == [dimensions]
        assert doc["environment"] in emf_metrics.ENVIRONMENT_ALLOW
    assert docs[-1]["LabQueueAgeMax"] == 17.5


def test_lab_emf_is_best_effort(monkeypatch):
    monkeypatch.setattr(emf_metrics, "_DISABLED", False)

    def fail(*args):
        raise RuntimeError("sink unavailable")

    monkeypatch.setattr(emf_metrics, "_emit", fail)
    emf_metrics.emit_lab_run_terminal("finished")
    emf_metrics.emit_lab_lease_takeover()
    emf_metrics.emit_lab_queue_age_max(1)


@pytest.mark.parametrize('older_queued', [False, True])
def test_idle_worker_recovers_expired_interactive_run(rig, monkeypatch, older_queued):
    rig.env.pop('LEAF_LAB_WORKER_IDLE_CLAIMS')
    if older_queued:
        store.create(rig.tenant, 'doc', 'older-queued', 1, 'a' * 64, worker.OPS_REVISION,
                     'b' * 64, 'lab-worker.v1', 'previous-build')
    store.create(rig.tenant, 'doc', 'run', 1, 'a' * 64, worker.OPS_REVISION,
                 'b' * 64, 'lab-worker.v1', 'previous-build')
    lease = store.claim(rig.tenant, 'run', 'previous-worker', 1,
                        build_revision='previous-build', color='active')
    block_id = rig.graph['blocks'][0]['id']
    assert store.append_events(rig.tenant, 'run', 'previous-worker', lease['fence'], [
        {'kind': 'value', 'block_id': block_id, 'payload': {'result': {'data': 7}}}])
    later = store._now() + timedelta(seconds=2)
    monkeypatch.setattr(store, '_now', lambda: later)
    instance = rig.make(slots=1)
    instance.tick()
    recovered = store.get(rig.tenant, 'run')
    assert recovered['lease_fence'] == lease['fence'] + 1
    terminal(rig)
    rows = events(rig)
    assert sum(row['kind'] == 'lease_takeover' for row in rows) == 1
    assert sum(row['kind'] == 'value' and row['block_id'] == block_id for row in rows) == 1
    assert store.get(rig.tenant, 'run')['claimed_color'] == 'idle'
    if older_queued:
        assert store.get(rig.tenant, 'older-queued')['state'] == 'queued'


@pytest.mark.parametrize('gate', ['paused', 'disabled', 'rail-off', 'activation'])
def test_idle_expired_recovery_preserves_operational_gates(rig, monkeypatch, gate):
    rig.env.pop('LEAF_LAB_WORKER_IDLE_CLAIMS')
    adapter = 'lab-activation.v1' if gate == 'activation' else 'lab-worker.v1'
    store.create(rig.tenant, 'doc', 'run', 1, 'a' * 64, worker.OPS_REVISION,
                 'b' * 64, adapter, 'previous-build')
    lease = store.claim(rig.tenant, 'run', 'previous-worker', 1,
                        build_revision='previous-build', color='active')
    later = store._now() + timedelta(seconds=2)
    monkeypatch.setattr(store, '_now', lambda: later)
    if gate == 'paused':
        store.set_paused(True, 'test', 'test')
    elif gate == 'disabled':
        rig.env['LEAF_LAB_WORKER_DISABLED'] = '1'
    elif gate == 'rail-off':
        monkeypatch.setattr(worker, 'lab_surface_enabled', lambda: False)
    rig.make().tick()
    row = store.get(rig.tenant, 'run')
    assert row['lease_fence'] == lease['fence']
    assert row['state'] == 'running'
    assert not any(event['kind'] == 'lease_takeover' for event in events(rig))


@pytest.mark.parametrize('refusal', ['graph_pin_mismatch', 'registry_changed'])
def test_idle_recovery_checks_execution_pins_before_evaluating(rig, monkeypatch, refusal):
    rig.env.pop('LEAF_LAB_WORKER_IDLE_CLAIMS')
    store.create(rig.tenant, 'doc', 'run', 1, 'a' * 64, worker.OPS_REVISION,
                 'b' * 64, 'lab-worker.v1', 'previous-build')
    assert store.claim(rig.tenant, 'run', 'previous-worker', 1,
                       build_revision='previous-build', color='active')
    later = store._now() + timedelta(seconds=2)
    monkeypatch.setattr(store, '_now', lambda: later)
    if refusal == 'graph_pin_mismatch':
        rig.artifact['sha256'] = 'c' * 64
    else:
        monkeypatch.setattr(store, 'registry_digest', lambda: 'changed')
    evaluated = []
    monkeypatch.setattr(worker, 'evaluate_graph', lambda *args, **kwargs: evaluated.append(True))
    rig.make().tick()
    terminal(rig, 'failed')
    assert not evaluated
    assert any(event['kind'] == 'failed' and event['payload']['reason'] == refusal
               for event in events(rig))


def test_two_idle_workers_recover_one_expired_run_once(rig, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    rig.env.pop('LEAF_LAB_WORKER_IDLE_CLAIMS')
    store.create(rig.tenant, 'doc', 'run', 1, 'a' * 64, worker.OPS_REVISION,
                 'b' * 64, 'lab-worker.v1', 'previous-build')
    lease = store.claim(rig.tenant, 'run', 'previous-worker', 1,
                        build_revision='previous-build', color='active')
    later = store._now() + timedelta(seconds=2)
    monkeypatch.setattr(store, '_now', lambda: later)
    ready = threading.Barrier(2)
    claimable = store.claimable
    def same_candidate(*args, **kwargs):
        rows = claimable(*args, **kwargs)
        assert [row['run_id'] for row in rows] == ['run']
        ready.wait(timeout=10)
        return rows
    monkeypatch.setattr(store, 'claimable', same_candidate)
    evaluated = []
    evaluate = worker.evaluate_graph
    def observed(*args, **kwargs):
        evaluated.append(True)
        return evaluate(*args, **kwargs)
    monkeypatch.setattr(worker, 'evaluate_graph', observed)
    instances = [rig.make(slots=1), rig.make(slots=1)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda instance: instance.tick(), instances))
    terminal(rig)
    assert len(evaluated) == 1
    assert store.get(rig.tenant, 'run')['lease_fence'] == lease['fence'] + 1
    assert sum(event['kind'] == 'lease_takeover' for event in events(rig)) == 1


@pytest.mark.parametrize('stop,confirmed', [
    ('cancel', True), ('cap', True), ('failure', True),
    ('cancel', False), ('cap', False), ('failure', False), ('lease', True)])
@pytest.mark.parametrize('failed_native', [False, True])
def test_worker_fences_all_primed_intents_and_retains_terminal_cause(monkeypatch, stop, confirmed, failed_native):
    """Inert worker lifecycle proof, independent of database integration fixtures."""
    from test_lab_tool_nodes import independent_corpus_rig, TENANT
    from lab_evaluate import RunBudgetExceeded
    import jobs

    rig = independent_corpus_rig(monkeypatch, ('a', 'b', 'c'))
    rig.durations.update(a=0, b=1000, c=1000)
    adapter_class = worker.CorpusNodeAdapter
    monkeypatch.setattr(worker, 'CorpusNodeAdapter',
        lambda *args, **kwargs: adapter_class(*args, sleep=rig.options['sleep'], **kwargs))
    recorded = []
    finished = []
    monkeypatch.setattr(worker, 'lab_surface_enabled', lambda: True)
    monkeypatch.setattr(worker.lab_tool_manifests, 'registry_for', lambda tenant: rig.registry)
    if not confirmed:
        monkeypatch.setattr(jobs, 'corpus_cleanup', lambda *args: None)
    row = {'tenant_id': TENANT, 'run_id': 'run', 'doc_id': 'doc', 'graph_revision': 2,
           'graph_sha256': 'a' * 64, 'registry_digest': 'registry',
           'adapter_revision': 'lab-worker.v1', 'corpus_authority_json': 'inert-authority'}
    run = worker._Run(row, {'fence': 1})

    def append(*args):
        if not rig.owned:
            return False
        recorded.extend(args[-1])
        return True

    fake_store = SimpleNamespace(paused=lambda: False, registry_digest=lambda: 'registry',
        corpus_authority=lambda row: rig.authority, owns_corpus_run=lambda *args: rig.owned,
        cancel_requested=lambda *args: rig.requested, append_events=append,
        cancel_corpus_job=lambda *args, deadline: rig.options['corpus_cancel'](args[-2], args[-1], deadline),
        finish=lambda *args, **kwargs: finished.append(args[-1]) or True)
    instance = worker.LabWorker(store=fake_store,
        artifacts=SimpleNamespace(get=lambda *args: {'graph': rig.graph, 'sha256': 'a' * 64}),
        clock=lambda: rig.now, lease_s=10000, env={},
        emit=SimpleNamespace(emit_lab_run_terminal=lambda *args: None))
    real_evaluate = worker.evaluate_graph

    def evaluate(graph, registry, *, tool_adapter, on_block, **kwargs):
        import lab_corpus_executor as corpus
        assert not rig.creates  # Dispatch now follows graph dependency order.
        # Model pending intents left by an older worker, which must still close.
        for block in graph['blocks']:
            context = tool_adapter._corpus_context(block['id'], block['settings'])
            job = corpus.submit_policy(context, idempotency_key=f"lab:run:{block['id']}:corpus:v1")
            tool_adapter._corpus_jobs[block['id']] = (context, job)
        if failed_native:
            # This intent is never observed, but its cancellation still needs
            # the matching factual receipt even after a native failure.
            rig.durable['lab:run:b:corpus:v1'].update(status='failed', ready_at=0)
        def first(block, values):
            on_block(block, values)
            if stop == 'cancel':
                run.cancel = rig.requested = True
                raise RunCancelled()
            if stop == 'cap':
                rig.now = 600
                raise RunBudgetExceeded()
            if stop == 'lease':
                rig.owned = False
                # A stale worker cannot publish another value or cancel a native job.
                on_block('stale', {'result': runtime_value('stale')})
                raise AssertionError('stale write was accepted')
            raise RuntimeError('inert parent failure')
        return real_evaluate(graph, registry, tool_adapter=tool_adapter, on_block=first, **kwargs)

    monkeypatch.setattr(worker, 'evaluate_graph', evaluate)
    try:
        instance._execute(run)
    finally:
        instance.stop()
    values = [event for event in recorded if event['kind'] == 'value']
    assert [event['block_id'] for event in values] == ['a']
    assert values[0]['payload']['result']['error'] is None
    if stop == 'lease':
        assert not finished and not rig.cancels
        assert run.lost
    else:
        state = 'cancelled' if stop == 'cancel' else 'failed'
        reason = {'cap': 'run_wall_cap', 'failure': 'worker_error'}.get(stop)
        payload = {'reason': reason} if reason else {}
        if not confirmed:
            payload['cleanup_confirmed'] = False
        assert finished == [state]
        assert recorded[-1] == {'kind': state, 'payload': payload}
        assert rig.cancels == [('b', 'job-b', stop != 'cancel'), ('c', 'job-c', stop != 'cancel')]
        assert rig.now == ((600 if stop == 'cap' else 0) + (0 if confirmed else 10))
    assert run.done.is_set()


@pytest.mark.parametrize('cancel_after_first', [False, True])
def test_worker_serial_dispatch_preserves_fresh_cancellation(monkeypatch, cancel_after_first):
    from test_lab_tool_nodes import independent_corpus_rig, TENANT
    import lab_corpus_executor as corpus

    rig = independent_corpus_rig(monkeypatch)
    monkeypatch.setattr(worker, 'lab_surface_enabled', lambda: True)
    monkeypatch.setattr(worker.lab_tool_manifests, 'registry_for', lambda tenant: rig.registry)
    submit = corpus.submit_policy
    def slow_admission(*args, **kwargs):
        job = submit(*args, **kwargs)
        rig.now += 5
        if cancel_after_first:
            rig.requested = True
        return job
    monkeypatch.setattr(corpus, 'submit_policy', slow_admission)
    row = {'tenant_id': TENANT, 'run_id': 'run', 'doc_id': 'doc', 'graph_revision': 2,
           'graph_sha256': 'a' * 64, 'registry_digest': 'registry',
           'adapter_revision': 'lab-worker.v1', 'corpus_authority_json': 'inert-authority'}
    finished = []
    fake_store = SimpleNamespace(paused=lambda: False, registry_digest=lambda: 'registry',
        corpus_authority=lambda row: rig.authority, owns_corpus_run=lambda *args: True,
        cancel_requested=lambda *args: rig.requested, append_events=lambda *args: True,
        finish=lambda *args, **kwargs: finished.append(args[-1]) or True)
    observed = []
    evaluate = worker.evaluate_graph
    def check_budget(*args, budget, tool_adapter, **kwargs):
        observed.append((budget.run_wall_s, tool_adapter._corpus_deadline))
        return evaluate(*args, budget=budget, tool_adapter=tool_adapter, **kwargs)
    monkeypatch.setattr(worker, 'evaluate_graph', check_budget)
    instance = worker.LabWorker(store=fake_store,
        artifacts=SimpleNamespace(get=lambda *args: {'graph': rig.graph, 'sha256': 'a' * 64}),
        clock=lambda: rig.now, lease_s=10000, env={},
        emit=SimpleNamespace(emit_lab_run_terminal=lambda *args: None))
    try:
        instance._execute(worker._Run(row, {'fence': 1}))
    finally:
        instance.stop()
    assert observed == [(600, None)]
    assert finished == (['cancelled'] if cancel_after_first else ['finished'])
    assert not rig.cancels and len(rig.creates) == (1 if cancel_after_first else 2)


@pytest.mark.parametrize('labels,durations', [
    (('single-evaluation',), (600,)),
    (('alpha-17', 'beta-29', 'gamma-43'), (310, 320, 330)),
    (('item-z', 'item-a', 'item-k'), (600, 601, 450)),
])
def test_worker_independent_corpus_budgets_attach_and_recover(monkeypatch, labels, durations):
    from test_lab_tool_nodes import independent_corpus_rig, TENANT
    rig = independent_corpus_rig(monkeypatch, labels)
    rig.durations.update(zip(labels, durations))
    # Exercise arbitrary material identities rather than labels used by the job fake.
    for block in rig.graph['blocks']:
        block['settings']['corpus']['material_id'] = str(uuid.uuid4())
        block['settings']['suite']['material_id'] = str(uuid.uuid4())
    cls = worker.CorpusNodeAdapter
    monkeypatch.setattr(worker, 'CorpusNodeAdapter',
        lambda *args, **kwargs: cls(*args, sleep=rig.options['sleep'], **kwargs))
    monkeypatch.setattr(worker, 'lab_surface_enabled', lambda: True)
    monkeypatch.setattr(worker.lab_tool_manifests, 'registry_for', lambda tenant: rig.registry)
    recorded, finished = [], []
    row = {'tenant_id': TENANT, 'run_id': 'run', 'doc_id': 'doc', 'graph_revision': 2,
           'graph_sha256': 'a' * 64, 'registry_digest': 'registry',
           'adapter_revision': 'lab-worker.v1', 'corpus_authority_json': 'authority'}
    interrupt = [len(labels) > 1]

    def append(*args):
        for event in args[-1]:
            recorded.append(dict(event, seq=len(recorded)))
            if event['kind'] == 'value' and interrupt[0]:
                rig.owned = False
                interrupt[0] = False
        return True

    fake_store = SimpleNamespace(paused=lambda: False, registry_digest=lambda: 'registry',
        corpus_authority=lambda row: rig.authority, owns_corpus_run=lambda *args: rig.owned,
        cancel_requested=lambda *args: False, append_events=append,
        list_events=lambda *args, **kwargs: recorded[:],
        cancel_corpus_job=lambda *args, deadline: rig.options['corpus_cancel'](args[-2], args[-1], deadline),
        finish=lambda *args, **kwargs: finished.append(args[-1]) or True)
    instance = worker.LabWorker(store=fake_store,
        artifacts=SimpleNamespace(get=lambda *args: {'graph': rig.graph, 'sha256': 'a' * 64}),
        clock=lambda: rig.now, lease_s=10000, env={},
        emit=SimpleNamespace(emit_lab_run_terminal=lambda *args: None))
    try:
        instance._execute(worker._Run(row, {'fence': 1}))
        if len(labels) > 1:
            assert not finished
            rig.owned = True
            instance._execute(worker._Run(row, {'fence': 2, 'takeover': True, 'committed_seq': 0}))
    finally:
        instance.stop()
    values = [event for event in recorded if event['kind'] == 'value']
    assert [event['block_id'] for event in values] == list(labels)
    assert len(rig.creates) == len(labels)
    assert finished == ['finished']
    for event, duration in zip(values, durations):
        value = event['payload']['result']
        if duration > 600:
            assert value['error'] == {'code': 'lab_corpus_job_timeout'}
        else:
            import json
            evidence = json.loads(value['data'])
            assert evidence['run_id'] == 'run'
            assert evidence['block_id'] == event['block_id']
            assert evidence['graph_revision'] == 2
            assert evidence['context']['corpus'] == next(
                block['settings']['corpus'] for block in rig.graph['blocks'] if block['id'] == event['block_id'])


@pytest.mark.parametrize('cleanup', ['cancel_error', 'receipt_error', 'later_receipt_error', 'reaped'])
def test_corpus_expiry_cleanup_controls_next_sibling(monkeypatch, cleanup):
    from test_lab_tool_nodes import independent_corpus_rig, TENANT
    import jobs

    labels = ('evaluation-83', 'evaluation-19')
    rig = independent_corpus_rig(monkeypatch, labels)
    rig.durations.update(zip(labels, (1000, 0)))
    adapter = worker.CorpusNodeAdapter(TENANT, 'run', **rig.options)
    cancel = adapter.corpus_cancel
    receipt_reads = []

    def cancel_job(block, job, deadline):
        if cleanup == 'cancel_error':
            rig.cancels.append((block, job, deadline))
            raise RuntimeError('transient cancel failure')
        return cancel(block, job, deadline)

    def receipt(job, tenant):
        receipt_reads.append((job, tenant))
        if cleanup == 'later_receipt_error' and len(receipt_reads) == 1:
            return None
        if cleanup != 'reaped':
            raise RuntimeError('transient receipt failure')
        return {'cancel': rig.receipts[job]['cancel'], 'reaped': True}

    adapter.corpus_cancel = cancel_job
    monkeypatch.setattr(jobs, 'corpus_cleanup', receipt)
    first, second = rig.graph['blocks']
    manifest = rig.registry['corpus-evaluator@1.0.0']
    result = adapter(first['id'], rig.trusted, manifest, {}, first['settings'], deadline_s=1)
    assert result == {'error': 'lab_corpus_job_timeout'}
    assert adapter.cleanup_blocked is (cleanup != 'reaped')
    assert rig.cancels == [(first['id'], 'job-' + first['id'], True)]
    reads = 0 if cleanup == 'cancel_error' else (2 if cleanup == 'later_receipt_error' else 1)
    assert receipt_reads == [('job-' + first['id'], TENANT)] * reads
    assert rig.now == (1.25 if cleanup == 'later_receipt_error' else 1)
    next_result = adapter(second['id'], rig.trusted, manifest, {}, second['settings'], deadline_s=1)
    if cleanup == 'reaped':
        assert 'outputs' in next_result
        assert not adapter._corpus_jobs
        assert rig.creates == [f'lab:run:{label}:corpus:v1' for label in labels]
    else:
        assert next_result == {'error': 'lab_corpus_cleanup_unconfirmed'}
        assert rig.creates == [f"lab:run:{first['id']}:corpus:v1"]
        assert first['id'] in adapter._corpus_jobs
    assert sum(kind == 'submit' for kind, _ in rig.trace) == len(rig.creates)


@pytest.mark.parametrize('failure', ['poll', 'after_cancel', 'submit'])
def test_corpus_store_error_blocks_next_sibling(monkeypatch, failure):
    from test_lab_tool_nodes import independent_corpus_rig, TENANT
    import jobs
    import lab_corpus_executor as corpus

    rig = independent_corpus_rig(monkeypatch, ('evaluation-83', 'evaluation-19'))
    rig.durations['evaluation-83'] = 1000
    adapter = worker.CorpusNodeAdapter(TENANT, 'run', **rig.options)
    get_job = jobs.get_job
    submit_policy = corpus.submit_policy

    def get(job_id):
        if ((failure == 'poll' and rig.now == 0.25)
                or (failure == 'after_cancel' and rig.cancels)):
            raise RuntimeError('transient job read failure')
        return get_job(job_id)

    def submit(context, *, idempotency_key):
        job_id = submit_policy(context, idempotency_key=idempotency_key)
        if failure == 'submit':
            raise RuntimeError('transient submit failure after job creation')
        return job_id

    monkeypatch.setattr(jobs, 'get_job', get)
    monkeypatch.setattr(corpus, 'submit_policy', submit)
    first, second = rig.graph['blocks']
    manifest = rig.registry['corpus-evaluator@1.0.0']
    result = adapter(first['id'], rig.trusted, manifest, {}, first['settings'], deadline_s=1)
    assert result == {'error': 'lab_corpus_job_timeout'}
    assert adapter.cleanup_blocked is True
    assert rig.now == {'poll': 0.25, 'after_cancel': 1, 'submit': 0}[failure]
    assert rig.cancels == ([(first['id'], 'job-' + first['id'], True)]
                           if failure == 'after_cancel' else [])
    next_result = adapter(second['id'], rig.trusted, manifest, {}, second['settings'], deadline_s=1)
    assert next_result == {'error': 'lab_corpus_cleanup_unconfirmed'}
    assert rig.creates == [f"lab:run:{first['id']}:corpus:v1"]
    assert sum(kind == 'submit' for kind, _ in rig.trace) == 1


@pytest.mark.parametrize('completed', [False, True])
def test_corpus_redelivery_uses_original_job_deadline(monkeypatch, completed):
    from datetime import datetime, timezone
    from test_lab_tool_nodes import independent_corpus_rig, TENANT
    import lab_corpus_executor as corpus

    rig = independent_corpus_rig(monkeypatch, ('arbitrary-evaluation',))
    rig.durations['arbitrary-evaluation'] = 0 if completed else 10000
    adapter = worker.CorpusNodeAdapter(TENANT, 'run', now=lambda: datetime.fromtimestamp(1000, timezone.utc),
                                       **rig.options)
    block = rig.graph['blocks'][0]
    context = adapter._corpus_context(block['id'], block['settings'])
    key = f"lab:run:{block['id']}:corpus:v1"
    corpus.submit_policy(context, idempotency_key=key)
    rig.durable[key]['created_at'] = 0
    result = adapter(block['id'], rig.trusted, rig.registry['corpus-evaluator@1.0.0'], {},
                     block['settings'], deadline_s=600)
    assert len(rig.creates) == 1
    assert rig.now == 0
    if completed:
        assert 'outputs' in result
        assert not rig.cancels
    else:
        assert result == {'error': 'lab_corpus_job_timeout'}
        assert rig.cancels == [(block['id'], 'job-' + block['id'], True)]


@pytest.mark.parametrize('signal', [worker.RunCancelled, worker.RunBudgetExceeded])
def test_corpus_worker_control_signal_during_poll(monkeypatch, signal):
    from test_lab_tool_nodes import independent_corpus_rig, TENANT

    rig = independent_corpus_rig(monkeypatch, ('first', 'second'))
    adapter = worker.CorpusNodeAdapter(TENANT, 'run', **rig.options)
    first = rig.graph['blocks'][0]

    def check_running(deadline):
        if first['id'] in adapter._corpus_jobs:
            raise signal()

    monkeypatch.setattr(adapter, '_corpus_running', check_running)
    with pytest.raises(signal):
        adapter(first['id'], rig.trusted, rig.registry['corpus-evaluator@1.0.0'],
                {}, first['settings'], deadline_s=600)
    assert adapter.cleanup_blocked
    assert len(rig.creates) == 1
