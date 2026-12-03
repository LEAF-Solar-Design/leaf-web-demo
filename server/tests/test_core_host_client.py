"""Core-host wire contracts against an ephemeral stdlib HTTP server."""
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
import time

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core_host_client as client

META = {"core_version": "0.6.1", "core_revision": "1450bc2d", "edition": "2023",
        "table_verification": "unverified",
        "table_verification_note": "The NEC tables are not yet independently verified against the printed code."}


def batch(value=None):
    return {"ok": True, "meta": dict(META), "results": [
        {"ok": True, "refused": False, "failure_reason": None, "value": value}]}


@pytest.fixture
def host(monkeypatch):
    state = {"response": batch({"checked": True, "passes": True, "string_voc": 1500.0}),
             "status": 200, "delay": 0, "trickle": 0, "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            state["requests"].append((self.path, None))
            self.respond()

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            state["requests"].append((self.path, json.loads(body)))
            self.respond()

        def respond(self):
            time.sleep(state["delay"])
            raw = state["response"]
            if not isinstance(raw, bytes):
                raw = json.dumps(raw).encode()
            try:
                self.send_response(state["status"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if state["trickle"]:
                    for value in raw:
                        self.wfile.write(bytes([value]))
                        self.wfile.flush()
                        time.sleep(state["trickle"])
                else:
                    self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("LEAF_CORE_HOST_URL", "http://127.0.0.1:" + str(server.server_port))
    yield state
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.mark.parametrize("name,path,item,value", [
    ("voc_check", "nec/voc-check", {"n": 20, "settings": {"voc_stc": 75,
        "temp_coeff_voc_percent_per_c": -0.3, "temp_min_c": 25, "max_dc_voltage": 1500}},
        {"checked": True, "passes": True, "string_voc": 1500}),
    ("conduit_fill", "nec/conduit-fill", {"conduit_type": "EMT", "conductors": [
        {"gauge": "10", "gauge_unit": "AWG", "insulation": "THWN2"}]},
        {"success": True, "trade_size": "1/2", "conduit_type": "EMT",
         "conductor_area_sq_in": .0211, "conduit_area_sq_in": .304, "fill_pct": 6.94,
         "max_fill_pct": 53, "total_conductors": 1, "failure_reason": None, "note": "NEC Ch9"}),
    ("ocpd", "nec/ocpd", {"kind": "feeder", "current_a": 80, "material": "Copper",
        "is_continuous": True}, {"continuous_current_a": 80, "min_ocpd_a": 100,
        "ocpd_rating_a": 100, "egc_gauge": "8 AWG", "note": "NEC 215.3"}),
    ("citation", "nec/citation", {"kind": "ampacity-correction", "base_ampacity": 30,
        "temp_factor": .8, "conduit_factor": .7}, {"article": "NEC 310.16", "result": 16.8}),
    ("workbook", "elec/workbook", {"cbs": [{"cb": 1, "n": 17, "inv": 1,
        "row": 1, "fd_ft": 200, "hr_ft": 0}], "options": {}},
        {"edition": "Nec2023", "cbs": [], "failures": 0}),
])
def test_endpoints(host, name, path, item, value):
    host["response"] = batch(value)
    assert getattr(client, name)("2023", [item]) == host["response"]
    assert host["requests"] == [("/v1/" + path, {"edition": "2023", "items": [item]})]


@pytest.mark.parametrize("endpoint,response", [
    ("healthz", {"ok": True}),
    ("version", {"core_version": "0.6.1", "core_revision": "1450bc2d", "host_build": "1.0"}),
])
def test_get_endpoints(host, endpoint, response):
    host["response"] = response
    assert getattr(client, endpoint)() == response


@pytest.mark.parametrize("url", ["http://example.com", "http://192.168.1.1:8135",
    "http://127.0.0.1.evil.test", "http://user@127.0.0.1", "http://[::]", "https://127.0.0.1"])
def test_non_loopback_refused(monkeypatch, url):
    monkeypatch.setenv("LEAF_CORE_HOST_URL", url)
    with pytest.raises(client.CoreHostError, match="^core_host_refused_request$"):
        client.healthz()


@pytest.mark.parametrize("items", [[{}] * 2001, [{"n": "x" * (2 * 1024 * 1024)}],
                                   [{"current_a": float("inf")}], None])
def test_local_bounds(host, items):
    with pytest.raises(client.CoreHostError, match="^core_host_refused_request$"):
        client.ocpd("2023", items)
    assert host["requests"] == []


@pytest.mark.parametrize("response", [b"private tenant body", {"ok": True, "results": []},
    {**batch(), "results": []}, batch(float("nan")), batch(float("inf")),
    {**batch(), "meta": {}}, {**batch(), "results": [{"ok": True, "refused": True}]}])
def test_invalid_response_is_closed(host, response):
    host["response"] = response
    with pytest.raises(client.CoreHostError) as caught:
        client.ocpd("2023", [{}])
    assert str(caught.value) == "core_host_invalid_response"


def test_timeout(host, monkeypatch):
    host["delay"] = .15
    monkeypatch.setattr(client, "TOTAL_TIMEOUT", .03)
    with pytest.raises(client.CoreHostError, match="^core_host_timeout$"):
        client.voc_check("2023", [{}])
    assert len(host["requests"]) == 1


def test_connection_refused_retried_once(monkeypatch):
    attempts = []

    def refused(*args, **kwargs):
        attempts.append(1)
        raise requests.ConnectionError(ConnectionRefusedError(errno.ECONNREFUSED, "private data"))

    monkeypatch.setattr(requests.Session, "request", refused)
    with pytest.raises(client.CoreHostError, match="^core_host_unavailable$"):
        client.ocpd("2023", [{}])
    assert len(attempts) == 2


def test_absolute_timeout_on_trickled_body(host, monkeypatch):
    host["trickle"] = .005
    monkeypatch.setattr(client, "TOTAL_TIMEOUT", .05)
    start = time.monotonic()
    with pytest.raises(client.CoreHostError, match="^core_host_timeout$"):
        client.voc_check("2023", [{}])
    assert time.monotonic() - start < .5


@pytest.mark.parametrize("status,code", [(302, "core_host_unavailable"),
    (400, "core_host_refused_request"), (413, "core_host_refused_request"),
    (500, "core_host_unavailable"), (504, "core_host_timeout")])
def test_status_errors_are_closed(host, status, code):
    host.update(status=status, response=b"private tenant error body")
    with pytest.raises(client.CoreHostError) as caught:
        client.ocpd("2023", [{}])
    assert str(caught.value) == code
    assert len(host["requests"]) == 1


def test_other_connection_errors_are_not_retried(monkeypatch):
    attempts = []

    def reset(*args, **kwargs):
        attempts.append(1)
        raise requests.ConnectionError("private reset")

    monkeypatch.setattr(requests.Session, "request", reset)
    with pytest.raises(client.CoreHostError, match="^core_host_unavailable$"):
        client.healthz()
    assert len(attempts) == 1


def test_domain_refusal_is_preserved(host):
    host["response"] = batch(None)
    host["response"]["results"][0].update(ok=False, refused=True, failure_reason="domain refusal")
    assert client.citation("2023", [{}]) == host["response"]
