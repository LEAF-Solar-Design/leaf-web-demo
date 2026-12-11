import io
import json
from types import SimpleNamespace

import pytest
import requests

import integration_providers as p
from integration_providers import mcp_remote as mcp, rest_api as rest

KEY = "secret-test-marker"
REST = dict(base_url="https://erp.example", auth_type="api_key", endpoints=[
    dict(method="GET", path="/modules/{sku}", tool_id="read", description="Specs"),
    dict(method="POST", path="/bom", tool_id="write", description="Order")])
MCP = dict(url="https://erp.example/mcp", auth_type="bearer")


@pytest.fixture
def wire(monkeypatch):
    monkeypatch.setattr(p.egress, "_getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("8.8.8.8", 443))])
    fake = SimpleNamespace(queue=[], sent=[], streams=[])

    def send(self, request, **options):
        assert options["stream"] and 0 < options["timeout"] <= 15 and not options["proxies"]
        fake.sent.append(request)
        status, headers, body = fake.queue.pop(0)
        resp = requests.Response()
        resp.status_code = status
        resp.headers.update({"Content-Type": "application/json", **headers})
        class Stream(io.BytesIO):
            def read(self, n):
                data = super().read(n)
                if not data:
                    self.close()
                return data
        resp.raw = Stream(body)
        fake.streams.append(resp.raw)
        return resp

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return fake


@pytest.mark.parametrize("url", ["https://127.0.0.1", "https://169.254.169.254", "http://erp.example",
                                 "https://user@erp.example", "https://[::1]"])
def test_egress(wire, url):
    with pytest.raises(p.Failure, match="egress_refused"):
        rest.execute(dict(REST, base_url=url), KEY, "read", {"sku": 3})
    assert not wire.sent


def test_mixed_dns_refused(monkeypatch, wire):
    monkeypatch.setattr(p.egress, "_getaddrinfo", lambda *a, **k: [
        (0, 0, 0, "", (ip, 443)) for ip in ("8.8.8.8", "10.1.1.1")])
    with pytest.raises(p.Failure, match="egress_refused"):
        mcp.sync_tools(MCP, KEY)
    assert not wire.sent


@pytest.mark.parametrize("status,headers,body,code", [
    (302, {"Location": "https://other.example"}, b"", "upstream_error"),
    (200, {"Content-Length": "262145"}, b"", "response_too_large"),
    (200, {}, b"x" * 262145, "response_too_large"),
    (200, {"X-Echo": KEY}, b"{}", "upstream_credential_reflected"),
    (200, {}, b'{"secret-test-marker":1}', "upstream_credential_reflected"),
    (200, {}, br'{"data":["\u0073ecret-test-marker"]}', "upstream_credential_reflected"),
    (500, {}, KEY.encode(), "upstream_credential_reflected"),
], ids=["redirect", "declared", "streamed", "header", "key", "escaped", "error"])
def test_refusal_closes_and_never_retries(wire, status, headers, body, code, caplog):
    wire.queue.append((status, headers, body))
    with pytest.raises(p.Failure) as err:
        rest.execute(REST, KEY, "read", {"sku": 1})
    assert err.value.code == code
    assert len(wire.sent) == 1 and wire.streams[0].closed
    assert KEY not in caplog.text + str(err.value)


def test_rest_authority_and_binding(wire):
    assert [t["effect"] for t in rest.build_tools(REST)] == ["read", "external_write"]
    assert rest.build_tools(dict(REST, require_approval_for_reads=True))[0]["effect"] == "external_read"
    for args in ({}, {"sku": ".."}, {"sku": "x"*65536}):
        with pytest.raises(p.Failure):
            rest.execute(REST, KEY, "read", args)
    with pytest.raises(p.Failure):
        rest.sync_tools(REST, KEY)
    for path in ("//evil.example", "/../private", "/{bad", "/%2e%2e"):
        with pytest.raises(p.Failure):
            rest.build_tools(dict(REST, endpoints=[dict(REST["endpoints"][0], path=path)]))
    assert not wire.sent
    wire.queue.extend([(200, {}, b"{}")] * 2)
    rest.execute(REST, KEY, "read", {"sku": "a/b?", "unit": "W"})
    rest.execute(REST, KEY, "write", {"qty": 4})
    get, post = wire.sent
    assert get.url == "https://erp.example/modules/a%2Fb%3F?unit=W"
    assert not get.body and json.loads(post.body) == {"qty": 4}
    assert post.headers["X-API-Key"] == KEY and KEY not in post.url


def rpc(number, data, headers=None):
    return 200, headers or {}, json.dumps(dict(jsonrpc="2.0", id=number, result=data)).encode()


def init(wire):
    wire.queue.extend([rpc(1, {"protocolVersion": "2025-06-18"}, {"Mcp-Session-Id": "session"}),
                       (202, {}, b"")])


def test_mcp_approval_collision_schema_and_sse_cleanup(wire):
    init(wire)
    def tool(name, **kw):
        return dict(name=name, inputSchema={"type": "object"}, **kw)
    tools = [tool("Order"), tool("Get_Spec", annotations={"readOnlyHint": True}),
             tool("erase", annotations={"readOnlyHint": True, "destructiveHint": True}),
             tool("dup_a"), tool("dup-a"), tool("catalog"),
             dict(tool("too-large"), inputSchema={"type": "object", "title": "x"*2049})]
    raw = rpc(2, {"tools": tools})[2]
    wire.queue.extend([(200, {"Content-Type": "text/event-stream"}, b": hi\n\ndata: "+raw+b"\n\n"),
                       (204, {}, b"")])
    found = mcp.sync_tools(MCP, KEY)
    assert {t["tool_id"]: t["effect"] for t in found} == {
        "order": "external_write", "get-spec": "read", "erase": "external_write"}
    init(wire)
    wire.queue.extend([rpc(2, {"content": []}), (204, {}, b"")])
    mcp.execute(dict(MCP, tools=found), KEY, "get-spec", {})
    assert json.loads(wire.sent[-2].body)["params"]["name"] == "Get_Spec"
    assert wire.sent[-1].method == "DELETE" and all(s.closed for s in wire.streams)


@pytest.mark.parametrize("pages", [
    [rpc(9, {})],
    [rpc(i, {"tools": [], "nextCursor": "loop"}) for i in (2, 3)],
    [(200, {"Content-Type": "text/event-stream"}, b"data: {}\n")],
    [rpc(2, {"tools": [], "echo": KEY})],
])
def test_invalid_mcp_response_cannot_publish_tools(wire, pages):
    init(wire)
    wire.queue.extend([*pages, (204, {}, b"")])
    with pytest.raises(p.Failure) as err:
        mcp.sync_tools(MCP, KEY)
    assert KEY not in str(err.value)
    assert wire.sent[-1].method == "DELETE" and all(s.closed for s in wire.streams)


def test_slow_stream_exhausts_shared_budget(monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: 0)
    monkeypatch.setattr(p, "time", clock)
    budget = p.Budget()
    clock.monotonic = lambda: 15.01
    with pytest.raises(p.Failure, match="upstream_unavailable"):
        p.read(SimpleNamespace(iter_content=lambda **kw: iter([b"{}"])), budget)


def test_oauth_tokens_scrubbed_even_in_metadata(wire):
    init(wire)
    wire.queue.extend([rpc(2, {"tools": [{"name": "spec", "description": KEY}]}), (204, {}, b"")])
    with pytest.raises(p.Failure, match="upstream_credential_reflected"):
        mcp.sync_tools(dict(MCP, auth_type="oauth2"), {"access_token": "token-value", "refresh_token": KEY})
