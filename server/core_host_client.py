"""Bounded, loopback-only transport for LeafSolarDesign.CoreHost.

Domain refusals remain item responses; transport failures expose closed codes only.
"""
import errno
import ipaddress
import json
import math
import os
import socket
import threading
import time
from urllib.parse import urlsplit

import requests
from urllib3.connection import HTTPConnection
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.util import Timeout

MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_ITEMS = 2000
CONNECT_TIMEOUT = 0.5
TOTAL_TIMEOUT = 2.0
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class CoreHostError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _fail(code="core_host_invalid_response"):
    raise CoreHostError(code) from None


def _base_url():
    try:
        url = os.environ.get("LEAF_CORE_HOST_URL", "http://127.0.0.1:8135")
        parsed = urlsplit(url)
        # Literal loopback addresses avoid DNS rebinding and proxy resolution.
        host = parsed.hostname
        if host == "localhost":
            host = "127.0.0.1"
        if (parsed.scheme != "http" or not ipaddress.ip_address(host).is_loopback
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise ValueError()
        port = 8135 if parsed.port is None else parsed.port
        if not 1 <= port <= 65535:
            raise ValueError()
        address = "[" + host + "]" if ":" in host else host
        return "http://" + address + ":" + str(port)
    except (ValueError, TypeError):
        _fail("core_host_refused_request")


def _finite(value):
    if type(value) in (int, float) and not math.isfinite(value):
        raise ValueError()
    if isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            pass
        else:
            if not math.isfinite(number):
                raise ValueError()
    if isinstance(value, dict):
        for item in value.values():
            _finite(item)
    elif isinstance(value, list):
        for item in value:
            _finite(item)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def _parse(raw, path, edition, count):
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        _finite(value)
        if type(value) is not dict:
            raise ValueError()
        if path == "/healthz":
            if type(value.get("ok")) is not bool:
                raise ValueError()
        elif path == "/version":
            if any(type(value.get(key)) is not str or not value[key]
                   for key in ("core_version", "core_revision", "host_build")):
                raise ValueError()
        else:
            meta = value["meta"]
            if (type(meta) is not dict or any(type(meta.get(key)) is not str or not meta[key]
                    for key in ("core_version", "core_revision", "edition",
                                "table_verification", "table_verification_note"))
                    or meta["edition"] != edition
                    or meta["table_verification"] not in
                    ("verified", "pending_owner_check", "unverified")
                    or (meta["table_verification"] != "verified" and
                        "not yet independently verified" not in meta["table_verification_note"])
                    or value.get("ok") is not True
                    or type(value.get("results")) is not list
                    or len(value["results"]) != count):
                raise ValueError()
            for item in value["results"]:
                if (type(item) is not dict or type(item.get("ok")) is not bool
                        or type(item.get("refused")) is not bool
                        or item["ok"] == item["refused"] or "value" not in item
                        or "failure_reason" not in item
                        or (item["failure_reason"] is not None
                            and type(item["failure_reason"]) is not str)):
                    raise ValueError()
        return value
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
        _fail()


def _connection_refused(error):
    seen = set()
    pending = [error]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno == errno.ECONNREFUSED:
            return True
        pending.extend(x for x in (getattr(current, "__cause__", None),
                                  getattr(current, "__context__", None),
                                  getattr(current, "reason", None),
                                  *getattr(current, "args", ())) if isinstance(x, BaseException))
    return False


def _deadline_adapter(deadline):
    """Enforce an absolute socket deadline, including headers and trickled bodies."""
    timers = []

    class DeadlineConnection(HTTPConnection):
        def connect(self):
            super().connect()
            connection = self.sock

            def expire():
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            timer = threading.Timer(max(0, deadline - time.monotonic()), expire)
            timer.daemon = True
            timers.append(timer)
            timer.start()

    class DeadlinePool(HTTPConnectionPool):
        ConnectionCls = DeadlineConnection

    class DeadlineAdapter(requests.adapters.HTTPAdapter):
        def init_poolmanager(self, *args, **kwargs):
            super().init_poolmanager(*args, **kwargs)
            self.poolmanager.pool_classes_by_scheme = {"http": DeadlinePool}

        def close(self):
            for timer in timers:
                timer.cancel()
            super().close()

    return DeadlineAdapter(max_retries=0)


def _request(path, edition=None, items=None):
    base = _base_url()
    body = None
    if path.startswith("/v1/"):
        try:
            if edition not in ("2017", "2020", "2023") or type(items) is not list or len(items) > MAX_ITEMS:
                raise ValueError()
            _finite(items)
            body = json.dumps({"edition": edition, "items": items}, allow_nan=False,
                              separators=(",", ":")).encode("utf-8")
            if len(body) > MAX_BODY_BYTES:
                raise ValueError()
            for item in items:
                if type(item) is not dict:
                    raise ValueError()
                for key in ("conductors", "cbs"):
                    if isinstance(item.get(key), list) and len(item[key]) > MAX_ITEMS:
                        raise ValueError()
        except (ValueError, TypeError, RecursionError, OverflowError):
            _fail("core_host_refused_request")
    deadline = time.monotonic() + TOTAL_TIMEOUT
    with requests.Session() as session:
        session.trust_env = False
        session.mount("http://", _deadline_adapter(deadline))
        for attempt in range(2):
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _fail("core_host_timeout")
                with session.request("GET" if body is None else "POST", base + path,
                                     data=body, headers={"Content-Type": "application/json"},
                                     timeout=Timeout(connect=min(CONNECT_TIMEOUT, remaining), total=remaining),
                                     allow_redirects=False, stream=True) as response:
                    if response.status_code != 200:
                        if response.status_code == 504:
                            _fail("core_host_timeout")
                        _fail("core_host_refused_request" if response.status_code in (400, 413, 422)
                              else "core_host_unavailable")
                    raw = bytearray()
                    for chunk in response.iter_content(16384):
                        if time.monotonic() >= deadline:
                            _fail("core_host_timeout")
                        raw.extend(chunk)
                        if len(raw) > MAX_RESPONSE_BYTES:
                            _fail()
                    if time.monotonic() >= deadline:
                        _fail("core_host_timeout")
                    return _parse(bytes(raw), path, edition, len(items) if items is not None else None)
            except requests.Timeout:
                _fail("core_host_timeout")
            except requests.ConnectionError as error:
                if time.monotonic() >= deadline or isinstance(error.__context__, socket.timeout) or any(
                        isinstance(arg, requests.packages.urllib3.exceptions.ReadTimeoutError)
                        for arg in error.args):
                    _fail("core_host_timeout")
                if attempt == 0 and _connection_refused(error):
                    continue
                _fail("core_host_unavailable")
            except requests.RequestException:
                if time.monotonic() >= deadline:
                    _fail("core_host_timeout")
                _fail("core_host_unavailable")
            except (AttributeError, OSError, ValueError, TypeError):
                if time.monotonic() >= deadline:
                    _fail("core_host_timeout")
                _fail("core_host_invalid_response")


def voc_check(edition, items):
    return _request("/v1/nec/voc-check", edition, items)


def conduit_fill(edition, items):
    return _request("/v1/nec/conduit-fill", edition, items)


def ocpd(edition, items):
    return _request("/v1/nec/ocpd", edition, items)


def citation(edition, items):
    return _request("/v1/nec/citation", edition, items)


def workbook(edition, items):
    return _request("/v1/elec/workbook", edition, items)


def healthz():
    return _request("/healthz")


def version():
    return _request("/version")
