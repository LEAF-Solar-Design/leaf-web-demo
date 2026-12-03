"""Python remains authoritative; optional bounded, value-free shadow telemetry."""
import copy
from concurrent.futures import Future
import json
import logging
import math
import os
import queue
import re
import threading
import time

# Host-controlled version text: keep only a bounded, plain version label.
_VERSION_LABEL = re.compile(r"[A-Za-z0-9.+_-]{0,100}")

_log = logging.getLogger(__name__)
_lock = threading.Lock()
_invalid_mode_logged = False


class _BoundedExecutor:
    def __init__(self):
        self._queue = queue.Queue(maxsize=64)
        self._lock = threading.Lock()
        self._stopped = False
        self._threads = []
        for index in range(2):
            thread = threading.Thread(target=self._run, name="nec-shadow-" + str(index), daemon=True)
            self._threads.append(thread)
            thread.start()

    def submit(self, function, *args):
        future = Future()
        with self._lock:
            if self._stopped:
                raise queue.Full()
            self._queue.put_nowait((future, function, args))
        return future

    def shutdown(self, timeout_s):
        with self._lock:
            if not self._stopped:
                self._stopped = True
                while True:
                    try:
                        future, _, _ = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    future.cancel()
                    _count(dropped=1)
                    self._queue.task_done()
                for _ in self._threads:
                    self._queue.put_nowait(None)
        deadline = time.monotonic() + max(0.0, timeout_s)
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(max(0.0, deadline - time.monotonic()))

    def _run(self):
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                future, function, args = item
                if future.set_running_or_notify_cancel():
                    try:
                        future.set_result(function(*args))
                    except Exception as error:
                        future.set_exception(error)
            finally:
                self._queue.task_done()


_executor = None
_executor_lock = threading.Lock()
# Two running jobs and at most 64 waiting jobs. Acquire before submit; never wait.
_slots = threading.BoundedSemaphore(66)
_stats = {key: 0 for key in ("submitted", "completed", "equal", "different", "error", "dropped", "skipped")}


def shutdown_shadow_executor(timeout_s: float = 2.0) -> None:
    """Drop waiting work and stop workers; a later shadow call can restart them."""
    global _executor
    try:
        with _executor_lock:
            executor = _executor
            _executor = None
        if executor is not None:
            executor.shutdown(timeout_s)
    except Exception:
        pass


def mode():
    global _invalid_mode_logged
    selected = os.environ.get("LEAF_NEC_AUTHORITY", "python")
    if selected in ("python", "shadow"):
        return selected
    with _lock:
        if not _invalid_mode_logged:
            _invalid_mode_logged = True
            _log.warning("nec_authority_invalid_mode; using python")
    return "python"


def _count(**counts):
    with _lock:
        for key, value in counts.items():
            _stats[key] += value


def shadow_stats():
    with _lock:
        return dict(_stats)


def observation_error():
    _count(error=1)
    try:
        _log.warning("nec_shadow_observation_error")
    except Exception:
        pass


def _plain(value):
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(item) for item in value]
    if hasattr(value, "__slots__"):
        return {key: _plain(getattr(value, key)) for key in value.__slots__}
    return value


def _citation(inputs, result):
    return "citation", [inputs], [_item(_plain(result))]


def _ocpd(inputs, result):
    refused = result.egc_gauge is None
    reason = "The core returned no EGC: OCPD exceeds the NEC 250.122 table." if refused else None
    return "ocpd", [inputs], [_item(_plain(result), refused, reason)]


def _conduit_fill(inputs, result):
    return "conduit_fill", [_plain(inputs)], [_item(_plain(result), not result.success, result.failure_reason)]


def _voc_check(inputs, result):
    # recommend evaluates a fully supplied NecVocGate.Check. Compare its
    # shared guard outputs, not the StringSizer-only override/recommendation.
    cold = result["voc_cold"]
    return "voc_check", [inputs], [_item({"checked": True, "passes": cold["passes"],
                                        "string_voc": cold["string_voltage"]})]


def _item(value, refused=False, reason=None):
    return {"ok": not refused, "refused": refused, "failure_reason": reason, "value": value}


_ADAPTERS = {"citation": _citation, "ocpd": _ocpd,
             "conduit-fill": _conduit_fill, "voc-check": _voc_check}


def _equal(python, core, citation=False):
    if type(python) is bool or type(core) is bool:
        return type(python) is type(core) and python == core
    if isinstance(python, (int, float)) and isinstance(core, (int, float)):
        return (math.isfinite(python) and math.isfinite(core)
                and abs(python - core) <= 1e-9 * max(1, abs(python), abs(core)))
    if isinstance(python, str) and isinstance(core, str):
        return (python.replace("\u2014", "-") if citation else python) == core
    if type(python) is dict and type(core) is dict:
        return python.keys() == core.keys() and all(_equal(python[k], core[k], citation) for k in python)
    if type(python) is list and type(core) is list:
        return len(python) == len(core) and all(_equal(a, b, citation) for a, b in zip(python, core))
    return type(python) is type(core) and python == core


def _compare(kind, edition, inputs, python_result):
    counts = {"equal": 0, "different": 0, "error": 0}
    differences = []
    core_version = None
    count = 1
    try:
        try:
            from . import core_host_client
        except ImportError:
            import core_host_client
        endpoint, items, expected = _ADAPTERS[kind](inputs, python_result)
        count = len(items)
        response = getattr(core_host_client, endpoint)(edition, items)
        if len(response["results"]) != count:
            raise ValueError()
        # Version text is host-controlled: retain only a bounded version label.
        version = response["meta"]["core_version"]
        if isinstance(version, str) and _VERSION_LABEL.fullmatch(version):
            core_version = version
        for index, (python, core) in enumerate(zip(expected, response["results"])):
            fields = []
            for flag in ("ok", "refused", "failure_reason"):
                if not _equal(python[flag], core[flag]):
                    fields.append(flag)
            actual = core["value"]
            # Top-level field names are fixed by our Python result classes.
            for field, value in python["value"].items():
                if not isinstance(actual, dict) or field not in actual or not _equal(
                        value, actual[field], kind == "citation"):
                    fields.append(field)
            if kind != "voc-check" and isinstance(actual, dict) and actual.keys() != python["value"].keys():
                fields.append("value_shape")
            counts["different" if fields else "equal"] += 1
            if fields:
                differences.append({"index": index, "fields": fields})
    except Exception:
        counts = {"equal": 0, "different": 0, "error": count}
    finally:
        _count(completed=1, **counts)
        _log.info("nec_shadow %s", json.dumps({"kind": kind, "edition": edition,
                  "item_count": count, **counts, "differences": differences,
                  "core_version": core_version}, separators=(",", ":")))


def shadow_compare(kind, edition, inputs, python_result):
    """Return the identical result immediately; shadow work never decides output."""
    global _executor
    if mode() != "shadow":
        return python_result
    if kind not in _ADAPTERS or edition not in ("2017", "2020", "2023"):
        _count(skipped=1)
        return python_result
    if not _slots.acquire(blocking=False):
        _count(dropped=1)
        return python_result
    try:
        snapshot = copy.deepcopy((inputs, python_result))
        with _executor_lock:
            if _executor is None:
                _executor = _BoundedExecutor()
            executor = _executor
        future = executor.submit(_compare, kind, edition, *snapshot)
        _count(submitted=1)
        future.add_done_callback(lambda _: _slots.release())
    except queue.Full:
        _slots.release()
        _count(dropped=1)
    except Exception:
        _slots.release()
        _count(error=1)
        _log.warning("nec_shadow_enqueue_error")
    return python_result
