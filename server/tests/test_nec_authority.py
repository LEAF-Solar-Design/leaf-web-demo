"""Shadow comparison cannot change Python authority or expose input values."""
from concurrent.futures import Future, ThreadPoolExecutor
import builtins
import importlib.util
import json
import logging
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core_host_client
import nec_authority as authority
import solar_nec as nec


class InlineExecutor:
    def submit(self, function, *args):
        future = Future()
        function(*args)
        future.set_result(None)
        return future


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    authority.shutdown_shadow_executor()
    monkeypatch.delenv("LEAF_NEC_AUTHORITY", raising=False)
    monkeypatch.setattr(authority, "_stats", dict.fromkeys(authority.shadow_stats(), 0))
    monkeypatch.setattr(authority, "_slots", threading.BoundedSemaphore(66))
    monkeypatch.setattr(authority, "_executor", InlineExecutor())
    monkeypatch.setattr(authority, "_invalid_mode_logged", False)
    yield
    authority.shutdown_shadow_executor()


def shadow_threads():
    return [thread for thread in threading.enumerate() if thread.name.startswith("nec-shadow-")]


def test_import_and_python_wired_function_start_no_workers(monkeypatch):
    assert not shadow_threads()
    monkeypatch.delitem(sys.modules, "core_host_client", raising=False)
    monkeypatch.delitem(sys.modules, "server.core_host_client", raising=False)

    def forbidden(*args, **kwargs):
        pytest.fail("module import attempted a host effect")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(threading.Thread, "start", forbidden)
    spec = importlib.util.spec_from_file_location("nec_authority", authority.__file__)
    fresh = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(fresh)
        assert "core_host_client" not in sys.modules
        assert "server.core_host_client" not in sys.modules
        assert not shadow_threads()
        monkeypatch.setitem(sys.modules, "nec_authority", fresh)
        monkeypatch.setenv("LEAF_NEC_AUTHORITY", "python")
        assert nec.size_feeder_ocpd(80).ocpd_rating_a == 100
        python = result()
        assert fresh.shadow_compare("ocpd", "2023", {}, python) is python
        assert fresh._executor is None
        assert not shadow_threads()
    finally:
        fresh.shutdown_shadow_executor()


@pytest.mark.parametrize("selected", [None, "python", "invalid", "SHADOW", ""])
def test_non_shadow_hooks_do_not_import_or_touch_host(monkeypatch, selected):
    from types import SimpleNamespace
    import solar_sizing_client as sizing

    response = SimpleNamespace(voc=50., bvoc=-.26, min_temp=-10.,
        simulation_results=SimpleNamespace(standard=SimpleNamespace(
            string_length=26., string_design_voltage=1500.)))
    baseline = sizing.recommend(response)
    if selected is not None:
        monkeypatch.setenv("LEAF_NEC_AUTHORITY", selected)
    original_import = builtins.__import__

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        forbidden_names = {"nec_authority", "core_host_client"}
        if name.split(".")[-1] in forbidden_names or forbidden_names.intersection(fromlist or ()):
            pytest.fail("non-shadow hook attempted an observer import")
        return original_import(name, globals, locals, fromlist, level)

    def forbidden(*args, **kwargs):
        pytest.fail("non-shadow hook attempted a host effect")

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(threading.Thread, "start", forbidden)
    monkeypatch.setattr(authority, "mode", forbidden)
    monkeypatch.setattr(authority, "observation_error", forbidden)
    assert sizing.recommend(response) == baseline
    assert nec.size_feeder_ocpd(80).ocpd_rating_a == 100
    assert nec.size_pv_source_ocpd(11.).ocpd_rating_a == 20
    assert nec.ampacity_correction_310_15b16(30., .8, .7).result == 30. * .8 * .7
    assert nec.voltage_drop_ac(10., 100., .5, .1, 1., 1, 240.).result > 0
    assert nec.size_for_circuit("10 AWG", 2, "10 AWG").success
    assert authority.shadow_stats()["submitted"] == 0


def test_first_shadow_call_starts_two_workers_and_can_restart(monkeypatch):
    monkeypatch.setattr(authority, "_executor", None)
    monkeypatch.setenv("LEAF_NEC_AUTHORITY", "shadow")
    called = threading.Event()

    def host(*_):
        called.set()
        return reply(authority._plain(result()))

    monkeypatch.setattr(core_host_client, "ocpd", host)
    assert not shadow_threads()
    python = result()
    assert authority.shadow_compare("ocpd", "2023", {}, python) is python
    first = authority._executor
    assert len(shadow_threads()) == 2
    assert called.wait(timeout=3)
    authority.shutdown_shadow_executor()
    assert not shadow_threads()
    assert authority._executor is None
    authority.shutdown_shadow_executor()
    called.clear()
    assert authority.shadow_compare("ocpd", "2023", {}, python) is python
    assert authority._executor is not first
    assert len(shadow_threads()) == 2
    assert called.wait(timeout=3)
    authority.shutdown_shadow_executor()
    assert not shadow_threads()
    assert authority.shadow_stats()["equal"] == 2


def test_concurrent_first_calls_create_one_executor(monkeypatch):
    monkeypatch.setattr(authority, "_executor", None)
    monkeypatch.setenv("LEAF_NEC_AUTHORITY", "shadow")
    monkeypatch.setattr(core_host_client, "ocpd", lambda *_: reply(authority._plain(result())))
    original = authority._BoundedExecutor
    created = []
    ready = threading.Barrier(8)
    slots = authority._slots

    class SynchronizedSlots:
        def acquire(self, blocking):
            acquired = slots.acquire(blocking=blocking)
            ready.wait(timeout=3)
            return acquired

        def release(self):
            slots.release()

    def create():
        # The construction itself must be inside the guard, regardless of timing.
        assert authority._executor_lock.locked()
        executor = original()
        created.append(executor)
        return executor

    monkeypatch.setattr(authority, "_slots", SynchronizedSlots())
    monkeypatch.setattr(authority, "_BoundedExecutor", create)
    python = result()
    try:
        with ThreadPoolExecutor(max_workers=8) as callers:
            futures = [callers.submit(authority.shadow_compare, "ocpd", "2023", {}, python)
                       for _ in range(8)]
            assert all(future.result(timeout=5) is python for future in futures)
        assert len(created) == 1
        assert authority._executor is created[0]
        assert len(shadow_threads()) == 2
        assert authority.shadow_stats()["submitted"] == 8
    finally:
        authority.shutdown_shadow_executor()
        for executor in created:
            executor.shutdown(2.0)


def test_shutdown_drops_queued_work_and_releases_slots(monkeypatch):
    monkeypatch.setattr(authority, "_executor", None)
    monkeypatch.setenv("LEAF_NEC_AUTHORITY", "shadow")
    entered = threading.Barrier(3)
    release = threading.Event()

    def blocked(*_):
        entered.wait(timeout=3)
        release.wait(timeout=5)
        return reply(authority._plain(result()))

    monkeypatch.setattr(core_host_client, "ocpd", blocked)
    executor = None
    try:
        for _ in range(2):
            authority.shadow_compare("ocpd", "2023", {}, result())
        executor = authority._executor
        entered.wait(timeout=3)
        for _ in range(64):
            authority.shadow_compare("ocpd", "2023", {}, result())
        authority.shutdown_shadow_executor(timeout_s=0.0)
        assert authority._executor is None
        assert authority.shadow_stats()["dropped"] == 64
    finally:
        release.set()
        if executor is not None:
            executor.shutdown(2.0)
    assert not shadow_threads()
    assert authority.shadow_stats()["completed"] == 2
    assert all(authority._slots.acquire(blocking=False) for _ in range(66))
    assert not authority._slots.acquire(blocking=False)


def result():
    return nec.OcpdSizingResult(80, 100, 100, "8 AWG", "private note")


def reply(value):
    return {"meta": {"core_version": "0.6.1"}, "results": [
        {"ok": True, "refused": False, "failure_reason": None, "value": value}]}


def test_default_python_returns_identical_result(monkeypatch):
    monkeypatch.setattr(core_host_client, "ocpd", lambda *_: pytest.fail("host called"))
    python = result()
    assert authority.mode() == "python"
    assert authority.shadow_compare("ocpd", "2023", {}, python) is python
    assert authority.shadow_stats()["submitted"] == 0


@pytest.mark.parametrize("selected", ["core", "invalid", "SHADOW", ""])
def test_invalid_mode_logs_once_without_value(monkeypatch, caplog, selected):
    monkeypatch.setenv("LEAF_NEC_AUTHORITY", selected)
    assert authority.mode() == authority.mode() == "python"
    assert len(caplog.records) == 1
    assert "using python" in caplog.text


@pytest.mark.parametrize("different", [False, True])
def test_shadow_counts_and_value_free_logs(monkeypatch, caplog, different):
    monkeypatch.setenv("LEAF_NEC_AUTHORITY", "shadow")
    python = result()
    value = authority._plain(python)
    if different:
        value["ocpd_rating_a"] = 125
    calls = []

    def host(edition, items):
        calls.append((edition, items))
        return reply(value)

    monkeypatch.setattr(core_host_client, "ocpd", host)
    with caplog.at_level(logging.INFO):
        assert authority.shadow_compare("ocpd", "2023", {"kind": "feeder", "current_a": 80}, python) is python
    assert calls == [("2023", [{"kind": "feeder", "current_a": 80}])]
    stats = authority.shadow_stats()
    assert stats["submitted"] == stats["completed"] == 1
    assert stats["different"] == int(different)
    assert stats["equal"] == int(not different)
    event = json.loads(caplog.records[-1].message.split(" ", 1)[1])
    assert event["core_version"] == "0.6.1"
    assert event["item_count"] == 1
    assert event["differences"] == ([{"index": 0, "fields": ["ocpd_rating_a"]}] if different else [])
    assert "private note" not in caplog.text
    assert "80" not in caplog.text
    assert "125" not in caplog.text


def test_full_queue_drops_without_waiting(monkeypatch):
    monkeypatch.setenv("LEAF_NEC_AUTHORITY", "shadow")
    release = threading.Event()
    entered = threading.Barrier(3)
    futures = []
    executor = ThreadPoolExecutor(max_workers=2)

    class TrackingExecutor:
        def submit(self, function, *args):
            future = executor.submit(function, *args)
            futures.append(future)
            return future

    def blocked(*args):
        # Only the first two tasks arrive before the main thread releases them.
        if not release.is_set():
            entered.wait(timeout=3)
            release.wait(timeout=3)
        return reply(authority._plain(result()))

    monkeypatch.setattr(authority, "_executor", TrackingExecutor())
    monkeypatch.setattr(core_host_client, "ocpd", blocked)
    try:
        for _ in range(2):
            authority.shadow_compare("ocpd", "2023", {}, result())
        entered.wait(timeout=3)
        for _ in range(64):
            authority.shadow_compare("ocpd", "2023", {}, result())
        start = time.monotonic()
        python = result()
        assert authority.shadow_compare("ocpd", "2023", {}, python) is python
        assert time.monotonic() - start < .2
        assert authority.shadow_stats()["dropped"] == 1
        assert authority.shadow_stats()["submitted"] == 66
    finally:
        release.set()
        executor.shutdown(wait=True)


def test_host_error_never_raised_or_logged(monkeypatch, caplog):
    monkeypatch.setenv("LEAF_NEC_AUTHORITY", "shadow")

    def fail(*args):
        raise RuntimeError("private drawing name")

    monkeypatch.setattr(core_host_client, "ocpd", fail)
    python = result()
    with caplog.at_level(logging.INFO):
        assert authority.shadow_compare("ocpd", "2023", {}, python) is python
    assert authority.shadow_stats()["error"] == 1
    assert "private drawing name" not in caplog.text


@pytest.mark.parametrize("a,b,equal", [(1.0, 1 + 1e-10, True), (1., 1.01, False),
    (float("nan"), float("nan"), False), (float("inf"), float("inf"), False),
    (True, 1, False), (False, False, True), ("a\u2014b", "a-b", False)])
def test_equality_rules(a, b, equal):
    assert authority._equal(a, b) is equal


def test_only_python_citation_text_is_normalized():
    assert authority._equal("a\u2014b", "a-b", citation=True)
    assert not authority._equal("a-b", "a\u2014b", citation=True)


def test_wired_functions_preserve_python_results(monkeypatch):
    baseline = nec.size_feeder_ocpd(80)
    monkeypatch.setenv("LEAF_NEC_AUTHORITY", "shadow")
    monkeypatch.setattr(core_host_client, "ocpd", lambda edition, items:
                        reply(authority._plain(baseline)))
    actual = nec.size_feeder_ocpd(80)
    assert authority._plain(actual) == authority._plain(baseline)
    assert authority.shadow_stats()["equal"] == 1


def test_other_nec_entry_points_enqueue_once(monkeypatch):
    monkeypatch.setenv("LEAF_NEC_AUTHORITY", "shadow")
    calls = []

    def capture(kind, edition, inputs, python):
        calls.append((kind, edition, inputs))
        return python

    monkeypatch.setattr(authority, "shadow_compare", capture)
    assert nec.ampacity_correction_310_15b16(30., .8, .7).result == 30. * .8 * .7
    assert nec.voltage_drop_ac(10., 100., .5, .1, 1., 1, 240.).result > 0
    assert nec.size_for_circuit("10 AWG", 2, "10 AWG").success
    assert nec.size_pv_source_ocpd(11.).ocpd_rating_a == 20
    assert [call[0] for call in calls] == ["citation", "citation", "conduit-fill", "ocpd"]
    assert all(call[1] == "2023" for call in calls)
    assert calls[1][2]["r_ohm_per1000_ft"] == .5


def test_cold_voc_entry_point_uses_percent_coefficient(monkeypatch):
    from types import SimpleNamespace
    import solar_sizing_client as sizing

    response = SimpleNamespace(voc=50., bvoc=-.26, min_temp=-10.,
        simulation_results=SimpleNamespace(standard=SimpleNamespace(
            string_length=26., string_design_voltage=1500.)))
    baseline = sizing.recommend(response)
    calls = []
    monkeypatch.setenv("LEAF_NEC_AUTHORITY", "shadow")

    def host(edition, items):
        calls.append(items)
        return reply({"checked": True, "passes": baseline["voc_cold"]["passes"],
                      "string_voc": baseline["voc_cold"]["string_voltage"]})

    monkeypatch.setattr(core_host_client, "voc_check", host)
    assert sizing.recommend(response) == baseline
    assert calls[0][0]["settings"]["temp_coeff_voc_percent_per_c"] == -.26
    assert authority.shadow_stats()["equal"] == 1


def test_enqueue_failure_cannot_change_result(monkeypatch, caplog):
    monkeypatch.setenv("LEAF_NEC_AUTHORITY", "shadow")

    class BrokenExecutor:
        def submit(self, *args):
            raise RuntimeError("private tenant")

    monkeypatch.setattr(authority, "_executor", BrokenExecutor())
    python = result()
    assert authority.shadow_compare("ocpd", "2023", {}, python) is python
    assert authority.shadow_stats()["error"] == 1
    assert "private tenant" not in caplog.text
    assert authority._slots.acquire(blocking=False)


def test_executor_queue_full_counts_drop(monkeypatch):
    import queue
    monkeypatch.setenv("LEAF_NEC_AUTHORITY", "shadow")

    class FullExecutor:
        def submit(self, *args):
            raise queue.Full()

    monkeypatch.setattr(authority, "_executor", FullExecutor())
    python = result()
    assert authority.shadow_compare("ocpd", "2023", {}, python) is python
    assert authority.shadow_stats()["dropped"] == 1
    assert authority.shadow_stats()["error"] == 0
