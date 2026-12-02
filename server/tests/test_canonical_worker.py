import uuid
import builtins
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from threading import Barrier, Event, current_thread
from types import SimpleNamespace

import pytest

import canonical_worker
from routers import jobs as jobs_router


REPO_ROOT = Path(__file__).resolve().parents[2]


def _project_main(monkeypatch, argv, schema_check):
    monkeypatch.setattr(sys, "argv", ["canonical_worker.py", *argv])
    monkeypatch.setattr(canonical_worker.platform_link, "_load_platform", lambda: (
        None, SimpleNamespace(assert_schema_current=schema_check), None))
    monkeypatch.setattr(canonical_worker.signal, "signal", lambda *_: None)


def _project_posture(monkeypatch, runtime="test", flag="1"):
    for name, value in (("LEAF_RUNTIME_ENV", runtime), ("LEAF_SOLAR_PROJECT_RUN_ENABLED", flag)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


def test_worker_project_schema_before_heartbeat(monkeypatch, capsys):
    store = FakeCanonicalJobs()
    calls = []

    def schema_check():
        calls.append("schema")
        raise RuntimeError("schema out of date")

    def forbidden(*args, **kwargs):
        pytest.fail("descriptor or execution before schema check")

    _project_posture(monkeypatch)
    _project_main(monkeypatch, ["--tool", "solar-settings", "--readiness", "--once"], schema_check)
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: store)
    monkeypatch.setattr(canonical_worker, "graph_worker_descriptor", forbidden, raising=False)
    monkeypatch.setattr(canonical_worker, "serve", forbidden)
    # An uncaught main exception makes the entrypoint exit nonzero, without spawning it.
    with pytest.raises(RuntimeError, match="schema out of date"):
        canonical_worker.main()
    assert calls == ["schema"]
    assert store.heartbeats == []
    assert capsys.readouterr().out == ""


def test_worker_project_idle_heartbeat(monkeypatch, capsys):
    import solar_project_jobs

    store = FakeCanonicalJobs()
    stop = Event()
    events, descriptors, prints = [], [], []
    expected = {"tool_name": "solar-settings", "runtime": "python-test",
                "source_revision": "sha256:" + "c" * 64, "source_sha256": "c" * 64}

    def descriptor(tool):
        descriptors.append(tool)
        assert events == ["schema"]
        return expected

    def heartbeat(*args):
        events.append("heartbeat")
        store.record_worker_heartbeat(*args)

    def idle(owner, **kwargs):
        assert owner == "w1"
        assert callable(kwargs.pop("on_renew"))
        assert kwargs == {"tool_name": "solar-settings", "lease_seconds": 30.0}
        assert events[-1] == "heartbeat"
        assert len(store.heartbeats) == events.count("delegate") + 1
        events.append("delegate")
        if events.count("delegate") == 2:
            stop.set()
        return False

    real_print = builtins.print

    def printed(*args, **kwargs):
        prints.append(kwargs)
        real_print(*args, **kwargs)

    _project_posture(monkeypatch)
    _project_main(monkeypatch, ["--tool", "solar-settings", "--readiness", "--worker-id", "w1"],
                  lambda: events.append("schema"))
    monkeypatch.setattr(canonical_worker.threading, "Event", lambda: stop)
    monkeypatch.setattr(canonical_worker, "graph_worker_descriptor", descriptor, raising=False)
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: SimpleNamespace(
        record_worker_heartbeat=heartbeat))
    monkeypatch.setattr(solar_project_jobs, "run_once", idle)
    monkeypatch.setattr(builtins, "print", printed)
    canonical_worker.main()
    assert events == ["schema", "heartbeat", "delegate", "heartbeat", "delegate"]
    assert descriptors == ["solar-settings"]
    assert store.heartbeats == [("w1", *expected.values())] * 2
    line = "LEAF_CANONICAL_WORKER_READY " + json.dumps({
        "worker_id": "w1", "tool_name": "solar-settings", "source_revision": expected["source_revision"]},
        separators=(",", ":")) + "\n"
    assert capsys.readouterr().out == line
    assert prints == [{"flush": True}]


def test_worker_project_heartbeat_failure(monkeypatch, capsys):
    import solar_project_jobs

    delegated = []

    def failed(*args):
        raise ConnectionError("heartbeat failed")

    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: SimpleNamespace(
        record_worker_heartbeat=failed))
    monkeypatch.setattr(solar_project_jobs, "run_once", lambda *a, **k: delegated.append(a))
    with pytest.raises(ConnectionError, match="heartbeat failed"):
        canonical_worker.serve(tool_name="solar-settings", worker_id="w1", project_readiness=True, once=True)
    assert delegated == []
    assert capsys.readouterr().out == ""


def test_worker_default_path_unchanged(monkeypatch, capsys):
    import solar_project_jobs

    store = FakeCanonicalJobs()
    calls, identities = [], []
    monkeypatch.setattr(canonical_worker, "worker_id", lambda: identities.append(1) or "generated")
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: store)
    monkeypatch.setattr(solar_project_jobs, "run_once", lambda *a, **k: calls.append((a, k)) or False)
    canonical_worker.serve(tool_name="solar-settings", once=True, project_readiness=False)
    assert calls == [(("generated",), {"tool_name": "solar-settings", "lease_seconds": 30.0})]
    assert store.heartbeats == []
    descriptor = {"tool_name": "string-autofill-opt", "runtime": "python-test",
                  "source_revision": "abc1234", "source_sha256": "a" * 64}
    monkeypatch.setattr(canonical_worker.autofill, "descriptor", lambda: descriptor)
    canonical_worker.serve(once=True)
    assert identities == [1, 1]
    assert store.heartbeats == [("generated", *descriptor.values())]
    assert store.claim_requests == [("generated", 30.0, "string-autofill-opt")]
    assert capsys.readouterr().out == ""


def test_graph_default_callback_omitted(monkeypatch):
    import solar_project_jobs

    calls = []
    monkeypatch.setattr(solar_project_jobs, "run_once", lambda *a, **k: calls.append((a, k)) or False)
    assert canonical_worker.run_once("w", tool_name="solar-settings", on_renew=None) is False
    assert calls == [(("w",), {"tool_name": "solar-settings", "lease_seconds": 30.0})]


def test_worker_project_flag_requires_graph_tool(monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid arguments reached the database")

    _project_main(monkeypatch, ["--tool", "string-autofill-opt", "--readiness"], forbidden)
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", forbidden)
    with pytest.raises(SystemExit) as exc:
        canonical_worker.main()
    assert exc.value.code == 2
    assert "--readiness requires a graph tool" in capsys.readouterr().err


READY_PREFIX = "LEAF_CANONICAL_WORKER_READY "
POSTURE_REFUSAL = "--readiness requires a local or test runtime with project Solar runs enabled"


def _graph_descriptor():
    return {"tool_name": "solar-settings", "runtime": "python-test",
            "source_revision": "sha256:" + "d" * 64, "source_sha256": "d" * 64}


def test_worker_project_ready_after_first_cycle(monkeypatch, capsys):
    import solar_project_jobs

    stop = Event()
    events = []
    real_print = builtins.print

    def printed(*args, **kwargs):
        if args and str(args[0]).startswith(READY_PREFIX):
            events.append("ready")
        real_print(*args, **kwargs)

    def cycle(owner, **kwargs):
        assert owner == "w1"
        events.append("cycle")
        if events.count("cycle") == 2:
            stop.set()
        return False

    monkeypatch.setattr(canonical_worker, "graph_worker_descriptor", lambda tool: _graph_descriptor())
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: SimpleNamespace(
        record_worker_heartbeat=lambda *args: events.append("heartbeat")))
    monkeypatch.setattr(solar_project_jobs, "run_once", cycle)
    monkeypatch.setattr(builtins, "print", printed)
    canonical_worker.serve(tool_name="solar-settings", worker_id="w1", project_readiness=True,
                           poll_seconds=0.05, stop_event=stop)
    assert events == ["heartbeat", "cycle", "ready", "heartbeat", "cycle"]
    assert capsys.readouterr().out.count(READY_PREFIX) == 1


def test_worker_project_no_ready_when_first_cycle_fails(monkeypatch, capsys):
    import solar_project_jobs

    heartbeats = []

    def failed(owner, **kwargs):
        raise ConnectionError("claim failed")

    monkeypatch.setattr(canonical_worker, "graph_worker_descriptor", lambda tool: _graph_descriptor())
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: SimpleNamespace(
        record_worker_heartbeat=lambda *args: heartbeats.append(args)))
    monkeypatch.setattr(solar_project_jobs, "run_once", failed)
    for once in (True, False):
        with pytest.raises(ConnectionError, match="claim failed"):
            canonical_worker.serve(tool_name="solar-settings", worker_id="w1", project_readiness=True,
                                   once=once, stop_event=Event())
    assert len(heartbeats) == 2
    assert capsys.readouterr().out == ""


def test_worker_project_refuses_outside_project_posture(monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("a refused posture reached the schema, the database or the loop")

    sentinel = "SENTINEL-RUNTIME-7f3a"
    cases = [(None, "1"), ("", "1"), ("production", "1"), ("staging", "1"), ("dev", "1"),
             ("localhost", "1"), (sentinel, "1"), ("test", None), ("test", "0"), ("test", "true"),
             ("test", " 1"), ("test", "1 "), ("local", "yes"), ("production", None)]
    for runtime, flag in cases:
        _project_posture(monkeypatch, runtime, flag)
        _project_main(monkeypatch, ["--tool", "solar-settings", "--readiness", "--once"], forbidden)
        monkeypatch.setattr(canonical_worker, "graph_worker_descriptor", forbidden, raising=False)
        monkeypatch.setattr(canonical_worker, "serve", forbidden)
        monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", forbidden)
        with pytest.raises(SystemExit) as exc:
            canonical_worker.main()
        assert exc.value.code == 2, (runtime, flag)
        captured = capsys.readouterr()
        assert captured.out == ""
        assert POSTURE_REFUSAL in captured.err, (runtime, flag)
        assert sentinel not in captured.err


def test_worker_project_accepts_local_and_test_posture(monkeypatch):
    class Reached(Exception):
        pass

    def schema_check():
        raise Reached()

    for runtime in ("test", "local", " Local ", "TEST"):
        _project_posture(monkeypatch, runtime, "1")
        _project_main(monkeypatch, ["--tool", "solar-settings", "--readiness", "--once"], schema_check)
        with pytest.raises(Reached):
            canonical_worker.main()


def test_project_posture_matches_admission_flag(monkeypatch):
    import solar_project_admission

    for flag in (None, "", "0", "1", " 1", "1 ", "true", "TRUE", "yes", "01"):
        _project_posture(monkeypatch, "test", flag)
        assert canonical_worker.project_posture_ok() is solar_project_admission.project_runs_enabled(), flag


def test_worker_id_grammar(monkeypatch, capsys):
    calls, schema = [], []
    monkeypatch.setattr(canonical_worker, "serve", lambda **kwargs: calls.append(kwargs))
    for valid in ("w1.A_b:c-d", "a" * 128, "-w1"):
        _project_main(monkeypatch, ["--worker-id=" + valid], lambda: schema.append(1))
        canonical_worker.main()
        assert calls[-1]["worker_id"] == valid
    for invalid in ("", "has space", "a" * 129, "w\n", "é"):
        _project_main(monkeypatch, ["--worker-id", invalid], lambda: pytest.fail("database touched"))
        with pytest.raises(SystemExit) as exc:
            canonical_worker.main()
        assert exc.value.code == 2
    assert len(calls) == len(schema) == 3
    assert capsys.readouterr().out == ""


def test_worker_base_option_abbreviations_unchanged(monkeypatch):
    # Every prefix the base parser accepted for its four options still resolves to that option.
    calls = []
    monkeypatch.setattr(canonical_worker, "serve", lambda **kwargs: calls.append(kwargs))
    cases = (("--once", None, "once", True),
             ("--tool", "solar-settings", "tool_name", "solar-settings"),
             ("--poll-seconds", "0.2", "poll_seconds", 0.2),
             ("--lease-seconds", "2.5", "lease_seconds", 2.5))
    tried = 0
    for full, value, key, expected in cases:
        for end in range(3, len(full) + 1):
            argv = [full[:end]] + ([value] if value is not None else [])
            _project_main(monkeypatch, argv, lambda: None)
            canonical_worker.main()
            assert calls[-1][key] == expected, (argv, calls[-1])
            tried += 1
    # One prefix per character after '--': --lease-seconds has thirteen prefixes.
    assert tried == len(calls) == 4 + 4 + 12 + 13


def test_worker_id_default_generator():
    import os
    import socket

    prefix = f"{socket.gethostname()}:{os.getpid()}:"
    first, second = canonical_worker.worker_id(), canonical_worker.worker_id()
    for value in (first, second):
        assert value.startswith(prefix)
        assert uuid.UUID(value[len(prefix):]).version == 4
    assert first != second


@pytest.mark.parametrize("selected", [
    [], ["solar-settings"], ["string-autofill-opt"], ["solar-settings", "arlo-design"],
], ids=["default", "single", "explicit-default", "repeat"])
def test_main_tool_default_and_explicit_selections(monkeypatch, selected):
    parsers, parsed, served = [], [], []
    parse_args = canonical_worker.argparse.ArgumentParser.parse_args

    def capture(parser, *args, **kwargs):
        parsers.append(parser)
        namespace = parse_args(parser, *args, **kwargs)
        parsed.append(namespace.tool)
        return namespace

    monkeypatch.setenv("LEAF_CANONICAL_MULTI_TOOL", "1")
    monkeypatch.setattr(canonical_worker.argparse.ArgumentParser, "parse_args", capture)
    monkeypatch.setattr(canonical_worker, "serve", lambda **kwargs: served.append(kwargs["tool_name"]))
    monkeypatch.setattr(canonical_worker, "_serve_tools", lambda worker_ids, **kwargs: served.extend(worker_ids))
    _project_main(monkeypatch, [arg for tool in selected for arg in ("--tool", tool)], lambda: None)

    canonical_worker.main()

    action = next(action for action in parsers[0]._actions if action.dest == "tool")
    assert action.default == canonical_worker.autofill.TOOL_NAME
    assert parsed == [selected if selected else canonical_worker.autofill.TOOL_NAME]
    assert served == (selected or [canonical_worker.autofill.TOOL_NAME])


@pytest.mark.parametrize("opt_in", [False, True], ids=["off", "on"])
def test_main_default_loop(monkeypatch, capsys, opt_in):
    calls, schema, handlers = [], [], {}
    if opt_in:
        monkeypatch.setenv("LEAF_CANONICAL_MULTI_TOOL", "1")
    else:
        monkeypatch.delenv("LEAF_CANONICAL_MULTI_TOOL", raising=False)
    monkeypatch.setenv("LEAF_CANONICAL_LEASE_SECONDS", "30")
    _project_main(monkeypatch, [], lambda: schema.append("schema"))
    monkeypatch.setattr(canonical_worker.signal, "signal", lambda sig, fn: handlers.update({sig: fn}))
    monkeypatch.setattr(canonical_worker, "worker_id", lambda: "legacy-generated-id")

    def cycle(owner, **kwargs):
        calls.append((owner, kwargs, current_thread()))
        handlers[canonical_worker.signal.SIGTERM](None, None)
        return False

    monkeypatch.setattr(canonical_worker, "run_once", cycle)
    assert canonical_worker.main() is None
    assert schema == ["schema"]
    assert calls == [("legacy-generated-id", {
        "lease_seconds": 30.0, "tool_name": "string-autofill-opt"}, current_thread())]
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("flag", [None, "0", "true", " 1", "1 "], ids=["none", "zero", "true", "lead", "tail"])
@pytest.mark.parametrize("health", [False, True], ids=["serve", "health"])
def test_multi_needs_opt_in(monkeypatch, capsys, flag, health):
    if flag is None:
        monkeypatch.delenv("LEAF_CANONICAL_MULTI_TOOL", raising=False)
    else:
        monkeypatch.setenv("LEAF_CANONICAL_MULTI_TOOL", flag)
    argv = ["--tool", "string-autofill-opt", "--tool", "solar-settings"]
    if health:
        argv.append("--health")
    _project_main(monkeypatch, argv,
                  lambda: pytest.fail("refused arguments reached schema"))
    with pytest.raises(SystemExit) as exc:
        canonical_worker.main()
    assert exc.value.code == 2
    assert "LEAF_CANONICAL_MULTI_TOOL" in capsys.readouterr().err


@pytest.mark.parametrize("extra,second", [([], "solar-settings"), (["--once"], "solar-solve-proposal"),
                                        (["--readiness"], "solar-solve-proposal")],
                         ids=["dup", "once", "ready"])
def test_multi_refuses_modes(monkeypatch, capsys, extra, second):
    monkeypatch.setenv("LEAF_CANONICAL_MULTI_TOOL", "1")
    _project_main(monkeypatch, ["--tool", "solar-settings", "--tool", second, *extra],
                  lambda: pytest.fail("refused arguments reached schema"))
    with pytest.raises(SystemExit) as exc:
        canonical_worker.main()
    assert exc.value.code == 2
    expected = "multiple --tool values cannot be used with" if extra else "duplicate --tool values"
    assert expected in capsys.readouterr().err


@pytest.mark.parametrize("base", [None, "manual", "w" * (128 - len(":string-autofill-opt"))],
                         ids=["host", "manual", "limit"])
def test_multi_cycles(monkeypatch, capsys, base):
    import solar_project_jobs

    tools = ("string-autofill-opt", "arlo-design", "solar-settings")
    handlers, counts, threads, schema = {}, {}, {}, []
    barrier = Barrier(len(tools))
    descriptors = {tool: {**_graph_descriptor(), "tool_name": tool} for tool in tools}
    owner_base = base or "task-host"

    class Cycles(FakeCanonicalJobs):
        def claim_next(self, owner, *, lease_seconds=30, tool_name=None, on_renew=None):
            assert callable(on_renew) if tool_name == "solar-settings" else on_renew is None
            assert schema == ["schema"]
            assert owner == f"{owner_base}:{tool_name}"
            assert canonical_worker._worker_id_argument(owner) == owner
            assert self.heartbeats.count((owner, *descriptors[tool_name].values())) == counts.get(tool_name, 0) + 1
            super().claim_next(owner, lease_seconds=lease_seconds, tool_name=tool_name)
            threads[tool_name] = current_thread()
            counts[tool_name] = counts.get(tool_name, 0) + 1
            if counts[tool_name] == 2:
                barrier.wait(timeout=5)
                handlers[canonical_worker.signal.SIGTERM](None, None)
            return None

    store = Cycles()
    argv = [arg for tool in tools for arg in ("--tool", tool)] + ["--poll-seconds", "0.05"]
    if base is not None:
        argv += ["--worker-id", base]
    monkeypatch.setenv("LEAF_CANONICAL_MULTI_TOOL", "1")
    monkeypatch.setenv("LEAF_CANONICAL_LEASE_SECONDS", "1")
    _project_posture(monkeypatch, runtime="staging", flag="0")
    _project_main(monkeypatch, argv, lambda: schema.append("schema"))
    monkeypatch.setattr(canonical_worker.signal, "signal", lambda sig, fn: handlers.update({sig: fn}))
    monkeypatch.setattr(canonical_worker.socket, "gethostname", lambda: "task-host")
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: store)
    monkeypatch.setattr(canonical_worker.autofill, "descriptor", lambda: descriptors[tools[0]])
    monkeypatch.setattr(canonical_worker.arlo_design, "descriptor", lambda: descriptors[tools[1]])
    monkeypatch.setattr(canonical_worker, "graph_worker_descriptor", lambda tool: descriptors[tool])
    monkeypatch.setattr(solar_project_jobs, "run_once", store.claim_next)
    assert canonical_worker.main() is None
    assert counts == dict.fromkeys(tools, 2)
    assert len(store.heartbeats) == len(store.claim_requests) == 6
    assert len(set(threads.values())) == 3
    assert all(thread.daemon and not thread.is_alive() for thread in threads.values())
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("ready", [False, True], ids=["multi", "ready"])
def test_graph_long_job_health(monkeypatch, capsys, ready):
    import solar_project_jobs

    tool, other = "solar-settings", "solar-string-add"
    owner = f"task:{tool}"
    now, rows, heartbeats, guards, checks, renewals = [0.0], {}, [], [], [], []
    job_id = uuid.UUID(int=1)

    def record(worker, tool_name, *descriptor):
        rows[worker] = (now[0], tool_name)
        heartbeats.append((worker, tool_name, *descriptor))

    def heartbeat(worker, *, max_age_seconds):
        observed, tool_name = rows[worker]
        return {"tool_name": tool_name} if now[0] - observed <= max_age_seconds else None

    store = SimpleNamespace(
        record_worker_heartbeat=record, worker_heartbeat=heartbeat,
        claim_project_graph_job=lambda *a, **k: {"job_id": job_id, "attempt": 2, "params": {}},
        heartbeat_project_graph_job=lambda *a, **k: renewals.append((a, k)) or True)

    def probe(expected):
        rows[f"task:{other}"] = (now[0], other)
        with pytest.raises(SystemExit) as exc:
            canonical_worker.main()
        assert exc.value.code == expected
        checks.append(expected)

    class Intervals:
        def wait(self, interval):
            # Check after each completed renewal, then advance the lease clock.
            if renewals:
                probe(0)
            if len(renewals) == 12:
                return True
            assert interval == 10.0
            now[0] += interval
            return False

    def prepare(job, *, conn):
        assert job["job_id"] == job_id
        guard = guards[0]
        guard._stop = Intervals()
        guard._renew()
        assert not guard.lost
        assert now[0] == 120.0  # Longer than the default 90-second health window.
        now[0] += 91.0
        probe(1)  # No renewal means the worker must eventually become unhealthy.
        return None

    monkeypatch.setenv("LEAF_CANONICAL_MULTI_TOOL", "1")
    _project_main(monkeypatch, ["--health", "--worker-id", "task", "--lease-seconds", "30",
                               "--tool", tool, "--tool", other], lambda: pytest.fail("health checked schema"))
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: store)
    monkeypatch.setattr(canonical_worker.platform_link, "platform_db", lambda: SimpleNamespace(
        run_transaction=lambda fn: fn(None)))
    monkeypatch.setattr(canonical_worker, "graph_worker_descriptor", lambda tool: _graph_descriptor())
    monkeypatch.setattr(solar_project_jobs.GraphLeaseGuard, "start", lambda guard: guards.append(guard))
    monkeypatch.setattr(solar_project_jobs.GraphLeaseGuard, "close", lambda guard: None)
    monkeypatch.setattr(solar_project_jobs, "prepare_project_graph_job", prepare)
    canonical_worker.serve(tool_name=tool, worker_id=owner, once=True,
                           graph_heartbeat=not ready, project_readiness=ready)
    assert checks == [0] * 12 + [1]
    assert heartbeats == [(owner, *_graph_descriptor().values())] * 13
    assert renewals == [((job_id, owner, 2), {"lease_seconds": 30.0})] * 12
    output = capsys.readouterr()
    assert "heartbeat stale or missing: solar-settings" in output.err
    assert output.out.count(READY_PREFIX) == int(ready)


@pytest.mark.parametrize("renewed", [True, False], ids=["callback", "lease"])
def test_graph_renew_fail_closed(renewed):
    import solar_project_jobs

    calls = []

    def heartbeat(*args, **kwargs):
        calls.append("lease")
        return renewed

    def failed():
        calls.append("worker")
        raise ConnectionError("worker heartbeat failed")

    guard = solar_project_jobs.GraphLeaseGuard(
        SimpleNamespace(heartbeat_project_graph_job=heartbeat), uuid.UUID(int=1), "w", 2, 30,
        on_renew=failed)
    guard._stop = SimpleNamespace(wait=lambda interval: False)
    guard._renew()
    assert guard.lost
    assert calls == (["lease", "worker"] if renewed else ["lease"])


@pytest.mark.parametrize("failure", ["raise", "return", "exit"])
def test_multi_stops_on_failure(monkeypatch, capsys, failure):
    started, stopped = Event(), Event()
    stops = []

    def loop(*, tool_name, stop_event, **kwargs):
        stops.append(stop_event)
        if tool_name == "string-autofill-opt":
            assert started.wait(5)
            if failure == "raise":
                raise ConnectionError("SECRET job params and error body")
            if failure == "exit":
                raise SystemExit("SECRET exit body")
            return
        started.set()
        assert stop_event.wait(5)
        stopped.set()

    monkeypatch.setenv("LEAF_CANONICAL_MULTI_TOOL", "1")
    _project_main(monkeypatch, ["--tool", "string-autofill-opt", "--tool", "solar-settings"], lambda: None)
    monkeypatch.setattr(canonical_worker, "serve", loop)
    with pytest.raises(SystemExit) as exc:
        canonical_worker.main()
    assert exc.value.code == 1
    assert stopped.is_set()
    assert len(stops) == 2 and stops[0] is stops[1] and stops[0].is_set()
    failure_class = {"raise": "ConnectionError", "return": "RuntimeError", "exit": "SystemExit"}[failure]
    assert capsys.readouterr() == ("", f"canonical worker loop failed: string-autofill-opt {failure_class}\n")


@pytest.mark.parametrize("signum", [canonical_worker.signal.SIGTERM, canonical_worker.signal.SIGINT],
                         ids=["term", "int"])
def test_multi_signal(monkeypatch, capsys, signum):
    handlers, stops = {}, []
    barrier = Barrier(2)

    def loop(*, tool_name, stop_event, **kwargs):
        stops.append(stop_event)
        barrier.wait(timeout=5)
        if tool_name == "solar-settings":
            handlers[signum](signum, None)
        assert stop_event.wait(5)

    monkeypatch.setenv("LEAF_CANONICAL_MULTI_TOOL", "1")
    _project_main(monkeypatch, ["--tool", "string-autofill-opt", "--tool", "solar-settings"], lambda: None)
    monkeypatch.setattr(canonical_worker.signal, "signal", lambda sig, fn: handlers.update({sig: fn}))
    monkeypatch.setattr(canonical_worker, "serve", loop)
    assert canonical_worker.main() is None
    assert len(stops) == 2 and stops[0] is stops[1] and stops[0].is_set()
    assert capsys.readouterr() == ("", "")


def test_multi_bounded_join(monkeypatch, capsys):
    started, release, finished = Event(), Event(), Event()
    threads = []

    def loop(*, tool_name, **kwargs):
        if tool_name == "solar-settings":
            threads.append(current_thread())
            started.set()
            release.wait(5)
            finished.set()
        else:
            assert started.wait(5)
            raise TimeoutError("SECRET")

    monkeypatch.setattr(canonical_worker, "serve", loop)
    try:
        with pytest.raises(SystemExit) as exc:
            canonical_worker._serve_tools({"solar-settings": "h:solar-settings", "string-autofill-opt": "h:string-autofill-opt"},
                                          stop_event=Event(), poll_seconds=0.01, lease_seconds=0.02)
        assert exc.value.code == 1
        assert threads[0].daemon
        assert not finished.is_set()
    finally:
        release.set()
        assert finished.wait(5)
        for thread in threads:
            thread.join(timeout=5)
    assert capsys.readouterr() == ("", "canonical worker loop failed: string-autofill-opt TimeoutError\n")


@pytest.mark.parametrize("state,count,base,extra,age", [
    ("ok", 2, None, [], 90), ("missing", 2, None, [], 90),
    ("stale", 2, "manual", ["--max-age-seconds", "40"], 40),
    ("wrong", 2, None, [], 90),
], ids=["all", "missing", "stale", "wrong"])
def test_task_health(monkeypatch, capsys, state, count, base, extra, age):
    tools = ["string-autofill-opt", "solar-settings"][:count]
    queries = []

    def forbidden(*args, **kwargs):
        pytest.fail("health probe claimed or mutated state")

    def heartbeat(owner, *, max_age_seconds):
        queries.append((owner, max_age_seconds))
        tool = owner.split(":", 1)[1]
        if tool == "solar-settings":
            if state in {"stale", "missing"}:
                return None
            if state == "wrong":
                return {"worker_id": owner, "tool_name": "solar-solve"}
        return {"worker_id": owner, "tool_name": tool}

    if count > 1:
        monkeypatch.setenv("LEAF_CANONICAL_MULTI_TOOL", "1")
    else:
        monkeypatch.delenv("LEAF_CANONICAL_MULTI_TOOL", raising=False)
    monkeypatch.setenv("LEAF_CANONICAL_LEASE_SECONDS", "30")
    argv = ["--health", *extra, *(arg for tool in tools for arg in ("--tool", tool))]
    if base is not None:
        argv += ["--worker-id", base]
    _project_main(monkeypatch, argv, forbidden)
    monkeypatch.setattr(canonical_worker.socket, "gethostname", lambda: "task-host")
    monkeypatch.setattr(canonical_worker, "serve", forbidden)
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: SimpleNamespace(
        worker_heartbeat=heartbeat, worker_health=forbidden, claim_next=forbidden,
        record_worker_heartbeat=forbidden))
    with pytest.raises(SystemExit) as exc:
        canonical_worker.main()
    assert exc.value.code == (0 if state == "ok" else 1)
    assert queries == [(f"{base or 'task-host'}:{tool}", age) for tool in tools]
    assert capsys.readouterr() == ("", "" if state == "ok" else
                                  "canonical worker heartbeat stale or missing: solar-settings\n")


@pytest.mark.parametrize("state", ["ok", "missing", "stale", "wrong"])
@pytest.mark.parametrize("owner", ["task1", "w" * 128], ids=["explicit", "limit"])
def test_single_tool_health(monkeypatch, capsys, state, owner):
    queries = []

    def forbidden(*args, **kwargs):
        pytest.fail("health probe claimed or mutated state")

    def heartbeat(worker_id, *, max_age_seconds):
        queries.append((worker_id, max_age_seconds))
        if state in {"missing", "stale"}:
            return None
        return {"worker_id": owner,
                "tool_name": "solar-solve" if state == "wrong" else "solar-settings"}

    monkeypatch.delenv("LEAF_CANONICAL_MULTI_TOOL", raising=False)
    _project_main(monkeypatch, ["--health", "--tool", "solar-settings", "--worker-id", owner,
                               "--max-age-seconds", "1"], forbidden)
    monkeypatch.setattr(canonical_worker, "serve", forbidden)
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: SimpleNamespace(
        worker_heartbeat=heartbeat, record_worker_heartbeat=forbidden, claim_next=forbidden))
    with pytest.raises(SystemExit) as exc:
        canonical_worker.main()
    assert exc.value.code == (0 if state == "ok" else 1)
    assert queries == [(owner, 15.0)]
    assert capsys.readouterr() == ("", "" if state == "ok" else
                                  "canonical worker heartbeat stale or missing: solar-settings\n")


@pytest.mark.parametrize("tools", [[], ["--tool", "solar-settings"]], ids=["default", "explicit"])
def test_single_tool_health_requires_worker_id(monkeypatch, capsys, tools):
    def forbidden(*args, **kwargs):
        pytest.fail("health without worker id reached the database or loop")

    _project_main(monkeypatch, ["--health", *tools], forbidden)
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", forbidden)
    monkeypatch.setattr(canonical_worker, "serve", forbidden)
    with pytest.raises(SystemExit) as exc:
        canonical_worker.main()
    assert exc.value.code == 2
    assert "single-tool --health requires --worker-id" in capsys.readouterr().err


def test_single_tool_run_and_health_use_same_id(monkeypatch, capsys):
    import solar_project_jobs

    store = FakeCanonicalJobs()
    queries = []

    def heartbeat(owner, *, max_age_seconds):
        queries.append(owner)
        return next(({"worker_id": row[0], "tool_name": row[1]}
                     for row in store.heartbeats if row[0] == owner), None)

    monkeypatch.setattr(store, "worker_heartbeat", heartbeat, raising=False)
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: store)
    monkeypatch.setattr(canonical_worker, "graph_worker_descriptor", lambda tool: _graph_descriptor())
    monkeypatch.setattr(solar_project_jobs, "run_once", lambda owner, on_renew, **kwargs:
                        store.claim_next(owner, **kwargs))
    monkeypatch.setenv("LEAF_CANONICAL_LEASE_SECONDS", "30")
    _project_posture(monkeypatch)
    argv = ["--tool", "solar-settings", "--worker-id", "task1"]
    _project_main(monkeypatch, [*argv, "--readiness", "--once"], lambda: None)
    canonical_worker.main()
    assert store.heartbeats == [("task1", *_graph_descriptor().values())]
    assert store.claim_requests == [("task1", 30.0, "solar-settings")]
    capsys.readouterr()
    _project_main(monkeypatch, [*argv, "--health"], lambda: pytest.fail("health checked schema"))
    with pytest.raises(SystemExit) as exc:
        canonical_worker.main()
    assert exc.value.code == 0
    assert queries == ["task1"]
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("health", [False, True], ids=["multi", "health"])
@pytest.mark.parametrize("base", ["w" * 128, "bad host"], ids=["long", "invalid"])
def test_task_id_refusal(monkeypatch, capsys, health, base):
    monkeypatch.setenv("LEAF_CANONICAL_MULTI_TOOL", "1")
    argv = ["--tool", "string-autofill-opt", "--tool", "solar-settings"]
    argv += ["--health"] if health else []
    _project_main(monkeypatch, argv, lambda: pytest.fail("invalid id reached schema"))
    monkeypatch.setattr(canonical_worker.socket, "gethostname", lambda: base)
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module",
                        lambda: pytest.fail("invalid id reached heartbeat query"))
    with pytest.raises(SystemExit) as exc:
        canonical_worker.main()
    assert exc.value.code == 2
    assert "worker id must be" in capsys.readouterr().err


def test_graph_worker_descriptor(monkeypatch, tmp_path):
    import dependency_health
    import solar_project_graph

    # Independent scope oracle: dropping any source must change the expected digest.
    manifest = (
        "builtins/solar_commit_solve.py", "builtins/solar_settings.py", "canonical_worker.py", "checkout_capability.py", "demo_actor.py", "deps.py",
        "leaf_cloud_client.py", "platform_link.py", "solar_design_graph.py", "solar_graph_context.py",
        "solar_graph_seed.py", "solar_local_graph.py", "solar_preset_sync.py", "solar_project.py",
        "solar_project_context.py", "solar_project_graph.py", "solar_project_jobs.py",
        "solar_project_sizing.py", "solar_project_solve.py", "solar_project_tools.py", "solar_proposal_candidate.py", "solar_settings_invalidation.py",
        "solar_sizing_client.py", "solar_sizing_power.py", "solar_solve_results.py",
        "solar_tools/__init__.py", "string_sizer_egress.py", "tenant_id_validator.py", "tool_validate.py", "write_loop.py",
    )
    assert canonical_worker.GRAPH_WORKER_MANIFEST == manifest
    assert canonical_worker.SUPPORTED_TOOLS == solar_project_graph.SUPPORTED_TOOLS
    paths = sorted((*manifest, "solar_tools/solar_settings.json"))
    for relative in paths:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / "server" / relative, target)
    descriptor = canonical_worker.graph_worker_descriptor
    first = descriptor("solar-settings", server_dir=tmp_path)
    assert first == descriptor("solar-settings", server_dir=tmp_path)
    assert first == descriptor("solar-settings")
    digest = hashlib.sha256()
    for relative in paths:
        raw = (tmp_path / relative).read_bytes()
        digest.update(relative.encode() + b"\0" + str(len(raw)).encode() + b"\0" + raw)
    assert first == {"tool_name": "solar-settings", "source_sha256": digest.hexdigest(),
                     "source_revision": "sha256:" + digest.hexdigest(),
                     "runtime": "python-" + ".".join(map(str, sys.version_info[:3]))}
    assert dependency_health._REVISION_RE.fullmatch(first["source_revision"])
    for relative in paths:
        path = tmp_path / relative
        raw = path.read_bytes()
        path.write_bytes(raw + b"\r\n")
        assert descriptor("solar-settings", server_dir=tmp_path) != first
        path.write_bytes(raw)
    # Raw bytes, never normalized text: the LF and CRLF spellings of one file hash differently.
    target = tmp_path / "solar_project_tools.py"
    original = target.read_bytes()
    lf = original.replace(b"\r\n", b"\n")
    crlf = lf.replace(b"\n", b"\r\n")
    assert lf != crlf
    target.write_bytes(lf)
    lf_descriptor = descriptor("solar-settings", server_dir=tmp_path)
    target.write_bytes(crlf)
    assert descriptor("solar-settings", server_dir=tmp_path) != lf_descriptor
    target.write_bytes(original)
    missing = tmp_path / "solar_project_jobs.py"
    missing.unlink()
    with pytest.raises(RuntimeError, match="solar_project_jobs.py"):
        descriptor("solar-settings", server_dir=tmp_path)
    with pytest.raises(RuntimeError, match="unknown-tool"):
        descriptor("unknown-tool")
    # Fresh import as the supervisor would do it; catches eager driver imports too.
    probe = '''
import builtins
original = builtins.__import__
def guarded(name, *args, **kwargs):
    if name == "psycopg" or name.startswith("psycopg."):
        raise AssertionError("descriptor imported psycopg")
    return original(name, *args, **kwargs)
builtins.__import__ = guarded
from canonical_worker import graph_worker_descriptor
import platform_link
def forbidden(*args, **kwargs):
    raise AssertionError("descriptor touched the database")
platform_link._load_platform = forbidden
platform_link._canonical_jobs_module = forbidden
graph_worker_descriptor("solar-settings")
'''
    result = subprocess.run([sys.executable, "-B", "-c", probe], cwd=REPO_ROOT / "server",
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


class FakeCanonicalJobs:
    def __init__(self, job=None, *, heartbeat_result=True):
        self.job = job
        self.heartbeat_result = heartbeat_result
        self.completed = []
        self.failed = []
        self.heartbeats = []
        self.job_heartbeats = []
        self.claim_requests = []
        self.lease_renewed = Event()

    def record_worker_heartbeat(self, *args):
        self.heartbeats.append(args)

    def claim_next(self, owner, *, lease_seconds=30, tool_name=None):
        self.claim_requests.append((owner, lease_seconds, tool_name))
        if self.job is not None and self.job.get("tool_name") != tool_name:
            return None
        job, self.job = self.job, None
        return job

    def heartbeat(self, job_id, owner, *, lease_seconds=30):
        self.job_heartbeats.append((job_id, owner, lease_seconds))
        self.lease_renewed.set()
        return self.heartbeat_result

    def complete_solve(self, job_id, owner, result, provenance):
        self.completed.append((job_id, owner, result, provenance))
        return "applied"

    def fail_or_retry(self, job_id, owner, error, provenance):
        self.failed.append((job_id, owner, error, provenance))
        return "failed"


def test_worker_runs_registered_adapter_and_completes(monkeypatch):
    store = FakeCanonicalJobs({"job_id": "job-1", "attempt": 2,
                               "tool_name": "string-autofill-opt", "params": {}})
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: store)
    monkeypatch.setattr(canonical_worker.autofill, "descriptor", lambda: {
        "tool_name": "string-autofill-opt", "runtime": "python-test",
        "source_revision": "abc123", "source_sha256": "c" * 64})
    monkeypatch.setitem(canonical_worker.ADAPTERS, "string-autofill-opt", lambda _params: {
        "solver_revision": "abc123", "source_sha256": "c" * 64,
        "runtime": "python-test", "solver_result": {"ok": True},
        "solver_input": {}, "request_sha256": "a" * 64,
        "input_sha256": "a" * 64, "result_sha256": "b" * 64})
    assert canonical_worker.run_once("worker-1") is True
    assert not store.failed
    assert store.heartbeats
    assert store.claim_requests == [("worker-1", 30.0, "string-autofill-opt")]
    assert store.completed[0][3] == {"attempt": 2, "execution_path": "local",
                                     "worker_id": "worker-1",
                                     "solver_revision": "abc123", "source_sha256": "c" * 64,
                                     "runtime": "python-test"}


def test_worker_completion_identity_cannot_be_spoofed_by_job_or_adapter(monkeypatch):
    spoofed = "caller-controlled-worker"
    store = FakeCanonicalJobs({
        "job_id": "job-owner-binding", "attempt": 1,
        "tool_name": "string-autofill-opt", "params": {"worker_id": spoofed},
    })
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: store)
    monkeypatch.setattr(canonical_worker.autofill, "descriptor", lambda: {
        "tool_name": "string-autofill-opt", "runtime": "python-test",
        "source_revision": "abc123", "source_sha256": "c" * 64})

    def spoofing_adapter(params):
        assert params["worker_id"] == spoofed
        return {
            "worker_id": spoofed,
            "solver_revision": "abc123", "source_sha256": "c" * 64,
            "runtime": "python-test", "solver_result": {"ok": True},
            "solver_input": {}, "request_sha256": "a" * 64,
            "input_sha256": "a" * 64, "result_sha256": "b" * 64,
        }

    monkeypatch.setitem(canonical_worker.ADAPTERS, "string-autofill-opt", spoofing_adapter)

    assert canonical_worker.run_once("verified-lease-owner") is True
    assert store.completed[0][1] == "verified-lease-owner"
    assert store.completed[0][3]["worker_id"] == "verified-lease-owner"
    assert store.completed[0][3]["worker_id"] != spoofed


def test_worker_leaves_unknown_adapter_unclaimed(monkeypatch):
    store = FakeCanonicalJobs({"job_id": "job-2", "attempt": 1,
                               "tool_name": "not-real", "params": {}})
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: store)
    monkeypatch.setattr(canonical_worker.autofill, "descriptor", lambda: {
        "tool_name": "string-autofill-opt", "runtime": "python-test",
        "source_revision": "abc123", "source_sha256": "c" * 64})
    assert canonical_worker.run_once("worker-2") is False
    assert not store.completed
    assert not store.failed
    assert store.job["tool_name"] == "not-real"
    assert store.claim_requests == [("worker-2", 30.0, "string-autofill-opt")]


def test_worker_idle_claim_is_false(monkeypatch):
    store = FakeCanonicalJobs()
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: store)
    monkeypatch.setattr(canonical_worker.autofill, "descriptor", lambda: {
        "tool_name": "string-autofill-opt", "runtime": "python-test",
        "source_revision": "abc123", "source_sha256": "c" * 64})
    assert canonical_worker.run_once("worker-idle") is False


def test_worker_retries_bounded_transient_solver_timeout(monkeypatch):
    store = FakeCanonicalJobs({"job_id": "job-timeout", "attempt": 1,
                               "tool_name": "string-autofill-opt", "params": {}})
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: store)
    monkeypatch.setattr(canonical_worker.autofill, "descriptor", lambda: {
        "tool_name": "string-autofill-opt", "runtime": "python-test",
        "source_revision": "abc123", "source_sha256": "c" * 64})
    monkeypatch.setitem(
        canonical_worker.ADAPTERS, "string-autofill-opt",
        lambda _params: (_ for _ in ()).throw(subprocess.TimeoutExpired("solver", 60)))

    assert canonical_worker.run_once("worker-timeout") is True
    assert store.failed[0][2]["retryable"] is True


def test_worker_does_not_terminalize_completion_infrastructure_failure(monkeypatch):
    store = FakeCanonicalJobs({"job_id": "job-complete-db", "attempt": 1,
                               "tool_name": "string-autofill-opt", "params": {}})
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: store)
    monkeypatch.setattr(canonical_worker.autofill, "descriptor", lambda: {
        "tool_name": "string-autofill-opt", "runtime": "python-test",
        "source_revision": "abc123", "source_sha256": "c" * 64})
    monkeypatch.setitem(canonical_worker.ADAPTERS, "string-autofill-opt", lambda _params: {
        "solver_revision": "abc123", "source_sha256": "c" * 64,
        "runtime": "python-test", "solver_result": {"ok": True},
        "solver_input": {}, "request_sha256": "a" * 64,
        "input_sha256": "a" * 64, "result_sha256": "b" * 64})
    monkeypatch.setattr(
        store, "complete_solve",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionError("database unavailable")))

    assert canonical_worker.run_once("worker-complete-db") is True
    assert store.failed == []


def test_worker_renews_lease_during_synchronous_solver(monkeypatch):
    store = FakeCanonicalJobs({"job_id": "job-long", "attempt": 1,
                               "tool_name": "string-autofill-opt", "params": {}})
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: store)
    monkeypatch.setattr(canonical_worker.autofill, "descriptor", lambda: {
        "tool_name": "string-autofill-opt", "runtime": "python-test",
        "source_revision": "abc123", "source_sha256": "c" * 64})

    def slow_adapter(_params):
        assert store.lease_renewed.wait(1.0)
        return {"solver_revision": "abc123", "source_sha256": "c" * 64,
                "runtime": "python-test", "solver_result": {"ok": True},
                "solver_input": {}, "request_sha256": "a" * 64,
                "input_sha256": "a" * 64, "result_sha256": "b" * 64}

    monkeypatch.setitem(canonical_worker.ADAPTERS, "string-autofill-opt", slow_adapter)
    assert canonical_worker.run_once("worker-long", lease_seconds=0.15) is True
    assert store.job_heartbeats == [("job-long", "worker-long", 0.15)]
    assert len(store.completed) == 1


def test_worker_does_not_commit_after_lease_renewal_is_rejected(monkeypatch):
    store = FakeCanonicalJobs({"job_id": "job-lost", "attempt": 1,
                               "tool_name": "string-autofill-opt", "params": {}},
                              heartbeat_result=False)
    monkeypatch.setattr(canonical_worker.platform_link, "_canonical_jobs_module", lambda: store)
    monkeypatch.setattr(canonical_worker.autofill, "descriptor", lambda: {
        "tool_name": "string-autofill-opt", "runtime": "python-test",
        "source_revision": "abc123", "source_sha256": "c" * 64})

    def lease_losing_adapter(_params):
        assert store.lease_renewed.wait(1.0)
        return {"solver_revision": "abc123", "source_sha256": "c" * 64,
                "runtime": "python-test", "solver_result": {"ok": True},
                "solver_input": {}, "request_sha256": "a" * 64,
                "input_sha256": "a" * 64, "result_sha256": "b" * 64}

    monkeypatch.setitem(canonical_worker.ADAPTERS, "string-autofill-opt", lease_losing_adapter)
    assert canonical_worker.run_once("worker-lost", lease_seconds=0.15) is True
    assert not store.completed
    assert not store.failed


def test_run_route_submits_canonical_tool_without_sqlite_mirror(monkeypatch):
    tool = {"name": "string-autofill-opt", "canonical_only": True,
            "capabilities": ["drawing.read"], "default_params": {}}
    context = {"org_id": "org-1", "project_id": "project-1",
               "authority_mode": "postgres_canonical"}
    submitted = []
    monkeypatch.setattr(jobs_router.deps, "find_tool", lambda *_args: tool)
    monkeypatch.setattr(jobs_router.jobs.platform_link, "resolve_submission_context",
                        lambda *_args: context)
    monkeypatch.setattr(jobs_router.jobs.platform_link, "submit_canonical_solve",
                        lambda *args: submitted.append(args) or "canonical-job-1")
    monkeypatch.setattr(jobs_router.jobs, "submit_job",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(
                            AssertionError("canonical route touched SQLite")))
    response = jobs_router.run(
        jobs_router.RunRequest(tool="string-autofill-opt", params={"groups": [{}],
                                                                          "panelsPerString": 10},
                                   dwg=str(uuid.uuid4()),
                                   catalog_digest=jobs_router.deps.catalog_tool_digest(tool)),
        tenant_id="tenant-1", x_org_id="org-1", x_project_id="project-1",
        idempotency_key="request-1", authorization="Bearer verified")
    assert response.status_code == 202
    assert b'"job_id":"canonical-job-1"' in response.body
    assert submitted[0][0] == context
    assert submitted[0][-2] == "request-1"


def test_canonical_tool_requires_project_context(monkeypatch):
    tool = {"name": "string-autofill-opt", "canonical_only": True,
            "capabilities": ["drawing.read"], "default_params": {}}
    monkeypatch.setattr(jobs_router.deps, "find_tool", lambda *_args: tool)
    monkeypatch.setattr(jobs_router.jobs.platform_link, "resolve_submission_context",
                        lambda *_args: None)
    response = jobs_router.run(
        jobs_router.RunRequest(
            tool="string-autofill-opt", params={},
            catalog_digest=jobs_router.deps.catalog_tool_digest(tool)),
        tenant_id="tenant-1", x_org_id=None, x_project_id=None,
        idempotency_key=None, authorization=None)
    assert response.status_code == 400
    assert b"X-Org-Id and X-Project-Id are required" in response.body


def test_canonical_identity_prefers_verified_subject_binding(monkeypatch):
    context = {"org_id": uuid.uuid4(), "project_id": uuid.uuid4(),
               "authority_mode": "postgres_canonical"}
    canonical = str(context["org_id"])
    monkeypatch.setattr(jobs_router.deps, "auth_live", lambda: True)
    binding = SimpleNamespace(platform_tenant_id=context["org_id"])
    store = SimpleNamespace(resolve_active_identity_binding=lambda authority, subject: (
        binding if (authority, subject) == ("auth0", "auth0|owner") else None))
    monkeypatch.setattr(jobs_router.jobs.platform_link, "platform_store", lambda: store)
    stale = jobs_router.deps.TenantContext(
        "stale-website-tenant", org_id="stale-website-org", subject="auth0|owner")
    assert jobs_router._canonical_tenant_id(stale, context) == canonical
    assert jobs_router._bound_tenant_id(stale) == canonical

    for tenant in (
        jobs_router.deps.TenantContext("foreign-tenant", org_id=canonical),
        jobs_router.deps.TenantContext(canonical, org_id=canonical, subject="auth0|foreign"),
        canonical,
    ):
        try:
            jobs_router._canonical_tenant_id(tenant, context)
        except ValueError as exc:
            assert "subject must match" in str(exc)
        else:
            raise AssertionError("mismatched platform identity was accepted")


def _fresh_heartbeat():
    """A heartbeat stamped NOW. The old fixture used `2099-01-01`, which made the
    lease look permanently fresh; the catalog's clock-skew bound refuses an
    observation more than one TTL into the future, so that stamp now (correctly)
    reports a REJECTED measurement rather than a live one. See the dedicated test
    below: that refusal is the point of this lane, not a casualty of it."""
    from datetime import datetime, timezone
    return {"runtime": "python-test", "source_revision": "abc123",
            "source_sha256": "c" * 64,
            "observed_at": datetime.now(timezone.utc).isoformat()}


def _by_id(response):
    return {c["id"]: c for c in response["capabilities"]}


def test_capability_projection_requires_live_worker_and_reports_entitlement(monkeypatch):
    context = {"org_id": "org-1", "project_id": "project-1",
               "authority_mode": "postgres_canonical"}
    monkeypatch.setattr(jobs_router.jobs.platform_link, "resolve_submission_context",
                        lambda *_args: context)
    monkeypatch.setattr(jobs_router.jobs.platform_link, "canonical_worker_health",
                        lambda _tool: _fresh_heartbeat())
    available = jobs_router.platform_capabilities(
        tenant="demo", x_org_id="org-1", x_project_id="project-1", authorization=None)
    # Selected BY ID, not by index: the route now emits all seven release-gate
    # capabilities in gate order, so `[0]` is `drawing.inspect`, not the solver.
    capability = _by_id(available)[jobs_router.SOLVE_CAPABILITY]
    assert capability["availability"]["state"] == "connected_degraded"
    assert capability["availability"]["reasonCode"] == "staging_gate_unverified"
    assert capability["availability"]["runtimeState"] == "degraded"
    assert capability["availability"]["fallback"] == {
        "mode": "read_only", "provenanceRequired": True}
    assert capability["availability"]["evidence"]
    assert capability["entitled"] is True

    restricted = jobs_router.platform_capabilities(
        tenant=jobs_router.deps.TenantContext("tenant", tier="restricted"),
        x_org_id="org-1", x_project_id="project-1", authorization=None)
    assert _by_id(restricted)[jobs_router.SOLVE_CAPABILITY]["entitled"] is False

    monkeypatch.setattr(jobs_router.jobs.platform_link, "canonical_worker_health",
                        lambda _tool: None)
    offline = jobs_router.platform_capabilities(
        tenant="demo", x_org_id="org-1", x_project_id="project-1", authorization=None)
    offline_solve = _by_id(offline)[jobs_router.SOLVE_CAPABILITY]
    assert offline_solve["availability"]["state"] == "failed_retryable"
    assert offline_solve["availability"]["evidence"] == []


def test_the_route_emits_every_release_gate_capability_fail_closed(monkeypatch):
    """L1.5. This route hand-built ONE descriptor inline and emitted nothing for
    the other six release gates, so the console could not even name them. All
    seven now come from the ratified catalog, and the six with no measurement come
    back LOCKED rather than missing: absent and locked are different answers and
    only one of them is honest."""
    import product_capability_availability as catalog

    context = {"org_id": "org-1", "project_id": "project-1",
               "authority_mode": "postgres_canonical"}
    monkeypatch.setattr(jobs_router.jobs.platform_link, "resolve_submission_context",
                        lambda *_args: context)
    monkeypatch.setattr(jobs_router.jobs.platform_link, "canonical_worker_health",
                        lambda _tool: _fresh_heartbeat())
    response = jobs_router.platform_capabilities(
        tenant="demo", x_org_id="org-1", x_project_id="project-1", authorization=None)

    # Exact ids, in exact release-gate order, straight from the catalog.
    assert [c["id"] for c in response["capabilities"]] == [
        entry.id for entry in catalog.PRODUCT_CAPABILITIES]

    # Labels and descriptions come from the catalog too, not from this route. The
    # solver's description was the one place server and console DISAGREED before
    # this lane: the route said "Run the canonical AutoFill target solver." while
    # leaf_website capabilityCatalog.ts said the catalog text.
    solve_entry = catalog.capability(jobs_router.SOLVE_CAPABILITY)
    solve = _by_id(response)[jobs_router.SOLVE_CAPABILITY]
    assert solve["label"] == solve_entry.label
    assert solve["description"] == solve_entry.description

    for descriptor in response["capabilities"]:
        if descriptor["id"] == jobs_router.SOLVE_CAPABILITY:
            continue
        availability = descriptor["availability"]
        assert availability["state"] == "locked_planned", descriptor["id"]
        assert availability["reasonCode"] == catalog.REASON_NO_MEASUREMENT
        assert availability["evidence"] == []
        # Round trip: everything emitted passes the validator that mirrors the
        # console's, so the browser cannot silently swallow any of it.
        assert catalog.is_well_formed_availability(availability) is True

    assert catalog.is_well_formed_availability(solve["availability"]) is True


def test_a_measurement_the_console_would_refuse_locks_with_a_distinct_reason(monkeypatch):
    """The silent failure this lane closes. A future-dated observation is exactly
    what the console clock-skew bound refuses, so emitting it produced a capability
    the browser dropped on the floor with NOTHING reporting why.

    Routed through the catalog the same payload becomes a locked capability
    carrying `live_availability_rejected_by_contract_validator`, distinguishable
    from having no measurement at all. That distinction is the point: an
    integrator defect must not look like an idle worker."""
    import product_capability_availability as catalog

    context = {"org_id": "org-1", "project_id": "project-1",
               "authority_mode": "postgres_canonical"}
    monkeypatch.setattr(jobs_router.jobs.platform_link, "resolve_submission_context",
                        lambda *_args: context)
    monkeypatch.setattr(jobs_router.jobs.platform_link, "canonical_worker_health",
                        lambda _tool: {"runtime": "python-test", "source_revision": "abc123",
                                       "source_sha256": "c" * 64,
                                       "observed_at": "2099-01-01T00:00:00+00:00"})
    response = jobs_router.platform_capabilities(
        tenant="demo", x_org_id="org-1", x_project_id="project-1", authorization=None)
    solve = _by_id(response)[jobs_router.SOLVE_CAPABILITY]
    assert solve["availability"]["state"] == "locked_planned"
    assert solve["availability"]["reasonCode"] == catalog.REASON_REJECTED_MEASUREMENT
    # NOT the absent-measurement reason: a refused payload and no payload must
    # never be reported the same way.
    assert solve["availability"]["reasonCode"] != catalog.REASON_NO_MEASUREMENT


def test_every_catalog_entitlement_name_is_mapped_or_explicitly_unmapped():
    """The two vocabularies do not overlap. `server/entitlements.py` speaks of
    run_read/run_write/solve/build; the catalog speaks of
    run_read/run/solve/review/author. An unmapped name resolves to False, which is
    fail-closed and correct, but it is INDISTINGUISHABLE from a real denial, so a
    capability whose entitlement nobody wired would read "not entitled" forever
    with nothing reporting why. Same silent-failure shape this lane exists to
    remove, so the gap is pinned here instead of left to drift."""
    import entitlements
    import product_capability_availability as catalog

    declared = {name for entry in catalog.PRODUCT_CAPABILITIES
                for name in entry.entitlements}
    mapped = set(jobs_router._ENTITLEMENT_POLICY_KEY)
    assert declared == mapped | jobs_router._UNMAPPED_ENTITLEMENTS, (
        "a catalog entitlement name is neither mapped to a policy capability nor "
        "recorded as deliberately unmapped; wire it or record it")
    # Every MAPPED name must name a real policy capability, or the mapping is a
    # typo that silently denies.
    for policy_key in jobs_router._ENTITLEMENT_POLICY_KEY.values():
        assert policy_key in entitlements.CAPABILITIES, policy_key
    # And no unmapped name may quietly become real without updating the map.
    assert jobs_router._UNMAPPED_ENTITLEMENTS.isdisjoint(entitlements.CAPABILITIES)


def test_entitlement_resolves_per_capability_not_from_one_hardcoded_key(monkeypatch):
    """The route used to read a single `solve` boolean and stamp it on the one
    descriptor it emitted. Seven capabilities declare four different entitlement
    names, so one key cannot answer for all of them."""
    context = {"org_id": "org-1", "project_id": "project-1",
               "authority_mode": "postgres_canonical"}
    monkeypatch.setattr(jobs_router.jobs.platform_link, "resolve_submission_context",
                        lambda *_args: context)
    monkeypatch.setattr(jobs_router.jobs.platform_link, "canonical_worker_health",
                        lambda _tool: None)

    # `hosted_starter` grants run_read but NOT solve, so the two must differ.
    starter = _by_id(jobs_router.platform_capabilities(
        tenant=jobs_router.deps.TenantContext("tenant", tier="hosted_starter"),
        x_org_id="org-1", x_project_id="project-1", authorization=None))
    assert starter[jobs_router.SOLVE_CAPABILITY]["entitled"] is False
    assert starter["drawing.check.electrical"]["entitled"] is False

    demo = _by_id(jobs_router.platform_capabilities(
        tenant="demo", x_org_id="org-1", x_project_id="project-1", authorization=None))
    assert demo[jobs_router.SOLVE_CAPABILITY]["entitled"] is True

    # `author` maps to the `build` policy capability, which demo holds, and which
    # `customization_service.stage` already enforces on the authoring path. A
    # projection that said "not entitled" here would have contradicted the
    # enforcement.
    assert demo["tool.author.company"]["entitled"] is True
    starter_authoring = _by_id(jobs_router.platform_capabilities(
        tenant=jobs_router.deps.TenantContext("tenant", tier="hosted_starter"),
        x_org_id="org-1", x_project_id="project-1", authorization=None))
    assert starter_authoring["tool.author.company"]["entitled"] is True, (
        "hosted_starter has build: True (Day-0 stranger flip), so authoring reads entitled")

    # An unmapped entitlement name denies for EVERY tier, including full-access
    # demo. Fail-closed by decision, pinned so it cannot drift open unnoticed.
    for capability_id in ("drawing.run.approved", "evidence.generate"):
        assert demo[capability_id]["entitled"] is False, capability_id

    # A capability that does not declare an entitlement carries no `entitled` key
    # at all: absent is not the same as false.
    assert "entitled" not in demo["drawing.inspect"]
    assert "entitled" not in demo["review.evidence"]


def test_a_lease_that_has_already_expired_reads_as_offline_not_malformed(monkeypatch):
    """The heartbeat query admits a row on `observed_at >= now - 15s`
    INCLUSIVELY, and the lease runs `observed + 15s`, so a row at the edge of the
    window has an `expiresAt` already in the past.

    Handing that to the catalog got it refused as
    `live_availability_rejected_by_contract_validator`, which means "the
    integrator emitted something malformed" and would send whoever read it hunting
    a wiring bug that does not exist. Ordinary lease expiry is the
    `canonical_worker_offline` case."""
    import product_capability_availability as catalog
    from datetime import datetime, timedelta, timezone

    context = {"org_id": "org-1", "project_id": "project-1",
               "authority_mode": "postgres_canonical"}
    monkeypatch.setattr(jobs_router.jobs.platform_link, "resolve_submission_context",
                        lambda *_args: context)
    stale = (datetime.now(timezone.utc)
             - timedelta(seconds=catalog.LEASE_TTL_SECONDS)).isoformat()
    monkeypatch.setattr(jobs_router.jobs.platform_link, "canonical_worker_health",
                        lambda _tool: {"runtime": "python-test", "source_revision": "abc123",
                                       "source_sha256": "c" * 64, "observed_at": stale})
    response = jobs_router.platform_capabilities(
        tenant="demo", x_org_id="org-1", x_project_id="project-1", authorization=None)
    solve = _by_id(response)[jobs_router.SOLVE_CAPABILITY]
    assert solve["availability"]["state"] == "failed_retryable"
    assert solve["availability"]["reasonCode"] == "canonical_worker_offline"
    # And specifically NOT the integrator-defect reason.
    assert solve["availability"]["reasonCode"] != catalog.REASON_REJECTED_MEASUREMENT
    assert catalog.is_well_formed_availability(solve["availability"]) is True


def test_an_unreadable_entitlement_policy_denies_every_capability(monkeypatch):
    """Fail closed on a broken policy, and do it for all seven rather than for the
    one key the route used to read."""
    context = {"org_id": "org-1", "project_id": "project-1",
               "authority_mode": "postgres_canonical"}
    monkeypatch.setattr(jobs_router.jobs.platform_link, "resolve_submission_context",
                        lambda *_args: context)
    monkeypatch.setattr(jobs_router.jobs.platform_link, "canonical_worker_health",
                        lambda _tool: None)

    import entitlements

    def boom(_tier, *_roles):
        raise entitlements.EntitlementsError("policy unreadable")

    monkeypatch.setattr(entitlements, "entitlements_for", boom)
    response = jobs_router.platform_capabilities(
        tenant="demo", x_org_id="org-1", x_project_id="project-1", authorization=None)
    # COUNT FIRST. Looping over "whatever descriptors exist" passed against the
    # parent too, because a route emitting ONE descriptor trivially satisfies it.
    # The claim is denial across every capability that declares an entitlement,
    # so the number of them is part of the claim.
    declaring = [d for d in response["capabilities"] if "entitled" in d]
    assert len(declaring) == 5, [d["id"] for d in declaring]
    for descriptor in declaring:
        assert descriptor["entitled"] is False, descriptor["id"]


def test_canonical_worker_container_contract_is_non_root_and_source_bound():
    dockerfile = (REPO_ROOT / "deploy" / "Dockerfile.canonical-worker").read_text()
    overlay = (REPO_ROOT / "docker-compose.canonical.yml").read_text()
    smoke = (REPO_ROOT / "scripts" / "canonical-container-smoke.py").read_text()

    assert "COPY --from=autofill_solver" in dockerfile
    assert "ARG AUTOFILL_SOLVER_REVISION" in dockerfile
    assert "AUTOFILL_SOLVER_REVISION=${AUTOFILL_SOLVER_REVISION}" in dockerfile
    assert "USER 65532:65532" in dockerfile
    assert "canonical_worker_health('string-autofill-opt')" in dockerfile
    assert "ARG AUTOFILL_SOLVER_REVISION" in dockerfile
    assert "AUTOFILL_SOLVER_REVISION=${AUTOFILL_SOLVER_REVISION}" in dockerfile
    assert "autofill-solver-sources.json" in dockerfile
    assert "attest_source" in dockerfile
    assert 'CMD ["python", "canonical_worker.py"' in dockerfile
    assert '"--lease-seconds", "30"' not in dockerfile

    assert "additional_contexts:" in overlay
    assert overlay.count("autofill_solver: ${AUTOFILL_SOLVER_CONTEXT:-../autofill-solver}") == 2
    assert overlay.count("AUTOFILL_SOLVER_REVISION: ${AUTOFILL_SOLVER_REVISION:?") == 2
    assert "condition: service_completed_successfully" in overlay
    assert "db.apply_migration()" in overlay
    postgres_block = overlay.split("  postgres:", 1)[1].split("  migrate:", 1)[0]
    assert "ports:" not in postgres_block

    assert "idempotent resubmission created another job" in smoke
    assert 'descriptor["source_revision"] != expected_revision' in smoke
    assert '"solverRevision": descriptor["source_revision"]' in smoke
    assert 'expected = {"jobs": 1, "solves": 1, "history": 1, "outbox": 2, "solvePins": 3}' in smoke


def test_autofill_descriptor_prefers_and_validates_exact_configured_revision(
        monkeypatch, tmp_path):
    from solver_adapters import autofill

    (tmp_path / "solver.py").write_text("def solve_targets(): pass\n", encoding="utf-8")
    revision = "a" * 40
    monkeypatch.setenv("AUTOFILL_SOLVER_REVISION", revision)
    monkeypatch.setattr(autofill, "_git_source_revision", lambda _root: None)
    assert autofill.descriptor(solver_root=tmp_path)["source_revision"] == revision

    monkeypatch.setenv("AUTOFILL_SOLVER_REVISION", "not-an-exact-commit")
    with pytest.raises(RuntimeError, match="exact lowercase 40-character commit"):
        autofill.descriptor(solver_root=tmp_path)


def test_autofill_descriptor_rejects_configured_checkout_mismatch(monkeypatch, tmp_path):
    from solver_adapters import autofill

    (tmp_path / "solver.py").write_text("def solve_targets(): pass\n", encoding="utf-8")
    monkeypatch.setenv("AUTOFILL_SOLVER_REVISION", "a" * 40)
    monkeypatch.setattr(autofill, "_git_source_revision", lambda _root: "b" * 40)
    with pytest.raises(RuntimeError, match="does not match the solver checkout"):
        autofill.descriptor(solver_root=tmp_path)


def test_autofill_descriptor_binds_runtime_revision_to_image_marker(monkeypatch, tmp_path):
    from solver_adapters import autofill

    revision = "a" * 40
    (tmp_path / "solver.py").write_text("def solve_targets(): pass\n", encoding="utf-8")
    (tmp_path / ".leaf-source-revision").write_text(revision + "\n", encoding="utf-8")
    monkeypatch.setattr(autofill, "_git_source_revision", lambda _root: None)
    monkeypatch.delenv("AUTOFILL_SOLVER_REVISION", raising=False)
    assert autofill.descriptor(solver_root=tmp_path)["source_revision"] == revision

    monkeypatch.setenv("AUTOFILL_SOLVER_REVISION", "b" * 40)
    with pytest.raises(RuntimeError, match="does not match the worker image"):
        autofill.descriptor(solver_root=tmp_path)


def test_run_route_returns_stored_entitlement_denial_verbatim(monkeypatch):
    """P1 floor: a stored-org denial raised at the canonical choke point comes
    back as the documented envelope, never rewrapped as BAD_PARAMS."""
    from fastapi.responses import JSONResponse

    tool = {"name": "string-autofill-opt", "canonical_only": True,
            "capabilities": ["drawing.read"], "default_params": {}}
    context = {"org_id": "org-1", "project_id": "project-1",
               "authority_mode": "postgres_canonical"}
    denial = JSONResponse(status_code=403, content={
        "entitlement_required": True, "required": "run_write", "tier": "restricted",
        "error": {"error_code": "ENTITLEMENT_REQUIRED",
                  "message": "denied", "retryable": False},
        "degraded_mode": False})

    def _deny(*_args, **_kwargs):
        raise jobs_router.jobs.platform_link.CanonicalEntitlementDenied(denial)

    monkeypatch.setattr(jobs_router.deps, "find_tool", lambda *_args: tool)
    monkeypatch.setattr(jobs_router.jobs.platform_link, "resolve_submission_context",
                        lambda *_args: context)
    monkeypatch.setattr(jobs_router.jobs.platform_link, "submit_canonical_solve", _deny)
    monkeypatch.setattr(jobs_router.jobs, "submit_job",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(
                            AssertionError("denied canonical run touched SQLite")))
    response = jobs_router.run(
            jobs_router.RunRequest(
                tool="string-autofill-opt", params={}, dwg=str(uuid.uuid4()),
                catalog_digest=jobs_router.deps.catalog_tool_digest(tool)),
        tenant_id="tenant-1", x_org_id="org-1", x_project_id="project-1",
        idempotency_key="request-denied-1", authorization="Bearer verified")
    assert response is denial


def test_run_route_invalid_policy_is_structured_503(monkeypatch, tmp_path):
    """A present-but-invalid entitlements file must refuse /api/run with the
    documented 503 envelope, never an unstructured 500."""
    import json

    bad = tmp_path / "bad-entitlements.json"
    bad.write_text("{this is not json", encoding="utf-8")
    monkeypatch.setenv("LEAF_ENTITLEMENTS_FILE", str(bad))
    tool = {"name": "demo-read-tool", "capabilities": ["drawing.read"], "default_params": {}}
    monkeypatch.setattr(jobs_router.deps, "find_tool", lambda *_args: tool)
    response = jobs_router.run(
            jobs_router.RunRequest(
                tool="demo-read-tool", params={},
                catalog_digest=jobs_router.deps.catalog_tool_digest(tool)),
        tenant_id="tenant-1", x_org_id=None, x_project_id=None,
        idempotency_key=None, authorization=None)
    assert response.status_code == 503
    body = json.loads(response.body)
    assert body["entitlement_required"] is True
    assert body["required"] == "run_read"
    assert body["tier"] == "demo"
    assert body["degraded_mode"] is False
    assert body["error"]["error_code"] == "INTERNAL"
    assert body["error"]["retryable"] is True


def test_run_route_non_utf8_policy_is_structured_503(monkeypatch, tmp_path):
    """UnicodeDecodeError is a ValueError, not an OSError — a non-UTF-8 policy
    file must still convert to the structured 503, never a bare 500."""
    import json

    bad = tmp_path / "binary-entitlements.json"
    bad.write_bytes(b"\xff\xfe\x00garbage\x9c")
    monkeypatch.setenv("LEAF_ENTITLEMENTS_FILE", str(bad))
    tool = {"name": "demo-read-tool", "capabilities": ["drawing.read"], "default_params": {}}
    monkeypatch.setattr(jobs_router.deps, "find_tool", lambda *_args: tool)
    response = jobs_router.run(
            jobs_router.RunRequest(
                tool="demo-read-tool", params={},
                catalog_digest=jobs_router.deps.catalog_tool_digest(tool)),
        tenant_id="tenant-1", x_org_id=None, x_project_id=None,
        idempotency_key=None, authorization=None)
    assert response.status_code == 503
    body = json.loads(response.body)
    assert body["error"]["error_code"] == "INTERNAL"
    assert body["error"]["retryable"] is True
