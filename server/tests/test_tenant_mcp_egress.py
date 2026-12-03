"""Tenant MCP egress refusals at discovery, exchange, and socket connect."""
import json
import socket
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from fastapi.testclient import TestClient

import tenant_mcp_egress
import tenant_mcp_store
from routers import tenant_mcp
from test_tenant_mcp import _app_with_capability_override, _seed_record, _TENANT


PREFIX = "/api/tenant/mcp-servers"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("LEAF_TENANT_MCP_DIR", str(tmp_path))
    for name in ("TENANT_MCP_FAKE_OAUTH", "LEAF_ENV", "LEAF_RUNTIME_ENV", "LEAF_APP_PUBLIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def dns(monkeypatch):
    hosts = {
        "mcp.example.com": ["93.184.215.14"],
        "as.example.com": ["93.184.215.14"],
        "internal.example.com": ["10.0.0.7"],
        "meta.example.com": ["169.254.170.2"],
        "mixed.example.com": ["93.184.215.14", "127.0.0.1"],
    }

    def resolve(host, port, **kwargs):
        if host not in hosts:
            raise socket.gaierror("fixture has no answer")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
                for address in hosts[host]]

    monkeypatch.setattr(tenant_mcp_egress, "_getaddrinfo", resolve)
    return hosts


@pytest.fixture
def peer(monkeypatch, dns):
    cfg = SimpleNamespace(
        calls=[], pr_status=200, location=None,
        pr={"authorization_servers": ["https://as.example.com"]},
        metadata={
            "registration_endpoint": "https://as.example.com/register",
            "token_endpoint": "https://as.example.com/token",
            "authorization_endpoint": "https://as.example.com/authorize",
            "revocation_endpoint": "https://as.example.com/revoke",
        },
    )

    def send(method, url, **kwargs):
        cfg.calls.append((method, url, kwargs))
        status = 200
        if method == "get" and url.endswith("/.well-known/oauth-protected-resource"):
            body, status = cfg.pr, cfg.pr_status
        elif method == "get" and url.endswith("/.well-known/oauth-authorization-server"):
            body = cfg.metadata
        elif method == "post" and url == "https://as.example.com/register":
            body, status = {"client_id": "fixture-client"}, 201
        elif method == "post" and url == "https://as.example.com/token":
            body = {"access_token": "fixture-access-token", "token_type": "bearer"}
        elif method == "head" or (method == "post" and url == "https://as.example.com/revoke"):
            body = {}
        else:
            raise AssertionError(f"unexpected outbound request: {method} {url}")
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode("utf-8")
        response._content_consumed = True
        if cfg.location:
            response.headers["Location"] = cfg.location
        return response

    for method in ("get", "post", "head"):
        monkeypatch.setattr(tenant_mcp.requests, method,
                            lambda url, _method=method, **kwargs: send(_method, url, **kwargs))
    return cfg


@pytest.fixture
def client():
    app = _app_with_capability_override()
    app.dependency_overrides[tenant_mcp._require_grant_owner] = lambda: _TENANT
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def _connect(client):
    record = _seed_record(_TENANT, "https://mcp.example.com/mcp")
    return record, client.post(f"{PREFIX}/{record['id']}/connect")


def _assert_refused(response, record):
    assert response.status_code == 400
    assert response.json()["error"]["error_code"] == "BAD_PARAMS"
    assert "egress_refused" in response.text
    assert "169.254" not in response.text
    assert "127.0.0.1" not in response.text
    assert "internal.example.com" not in response.text
    assert "meta.example.com" not in response.text
    assert "authorize_url" not in response.json()
    stored = tenant_mcp_store.get_record(_TENANT, record["id"])
    assert stored["state"] == "error"
    assert stored["error_detail"] == "egress_refused"


def _callback(client, connected):
    state = parse_qs(urlsplit(connected.json()["authorize_url"]).query)["state"][0]
    return client.get(PREFIX + "/callback", params={"state": state, "code": "fixture-code"})


def test_is_public_address_refuses_special_blocks():
    for address in (
        "169.254.170.2", "169.254.169.254", "127.0.0.1", "10.1.2.3", "172.16.0.1",
        "192.168.1.1", "100.64.0.1", "0.0.0.0", "224.0.0.1", "::1", "::", "fe80::1",
        "fc00::1", "::ffff:127.0.0.1", "::ffff:169.254.170.2", "64:ff9b::a00:1",
        "2001:db8::1", "fe80::1%eth0", "not-an-ip",
    ):
        assert not tenant_mcp_egress.is_public_address(address), address
    for address in ("93.184.215.14", "8.8.8.8", "2606:4700:4700::1111", "::ffff:8.8.8.8"):
        assert tenant_mcp_egress.is_public_address(address), address


@pytest.mark.parametrize("url,reason", [
    ("http://mcp.example.com/x", "scheme"),
    ("javascript:alert(1)", "scheme"),
    ("https://169.254.170.2/x", "address"),
    ("https://127.0.0.1/x", "address"),
    ("https://10.0.0.5/x", "address"),
    ("https://user@mcp.example.com/x", "host"),
    ("https://localhost/x", "host"),
    ("https://internal.example.com/x", "address"),
    ("https://meta.example.com/x", "address"),
    ("https://mixed.example.com/x", "address"),
    ("https://unknown.example.com/x", "resolution"),
])
def test_check_outbound_url_refusals(dns, url, reason):
    with pytest.raises(tenant_mcp_egress.TenantEgressRefused) as exc:
        tenant_mcp_egress.check_outbound_url(url)
    assert exc.value.reason == reason
    assert str(exc.value) == f"tenant_egress_refused: {reason}"
    assert url not in str(exc.value)
    host = urlsplit(url).hostname
    if host:
        assert host not in str(exc.value)


def test_check_outbound_url_allows_public_https(dns):
    tenant_mcp_egress.check_outbound_url("https://mcp.example.com/x")


def test_connect_refuses_link_local_authorization_server(client, peer):
    peer.pr = {"authorization_servers": ["https://169.254.170.2"]}
    record, response = _connect(client)
    _assert_refused(response, record)
    assert all("169.254" not in url for _, url, _ in peer.calls)


@pytest.mark.parametrize("field,url", [
    ("registration_endpoint", "https://127.0.0.1/register"),
    ("token_endpoint", "https://internal.example.com/token"),
    ("revocation_endpoint", "https://meta.example.com/revoke"),
    ("registration_endpoint", "http://as.example.com/register"),
])
def test_connect_refuses_loopback_and_private_discovered_endpoints(client, peer, field, url):
    peer.metadata[field] = url
    record, response = _connect(client)
    _assert_refused(response, record)
    assert all(method != "post" for method, _, _ in peer.calls)


def test_metadata_redirect_to_private_address_is_not_followed(client, peer):
    peer.pr_status = 302
    peer.location = "http://169.254.170.2/v2/credentials"
    _, response = _connect(client)
    assert response.status_code == 502
    assert "metadata_missing" in response.text
    assert len(peer.calls) == 1
    method, _, kwargs = peer.calls[0]
    assert method == "get"
    assert kwargs["allow_redirects"] is False
    assert kwargs["proxies"] == {"http": None, "https": None}


@pytest.mark.parametrize("url", ["javascript:alert(1)", "http://as.example.com/authorize"])
def test_connect_refuses_javascript_authorization_endpoint(client, peer, url):
    peer.metadata["authorization_endpoint"] = url
    record, response = _connect(client)
    _assert_refused(response, record)
    assert all(method != "post" for method, _, _ in peer.calls)


def test_public_https_server_connects(client, peer):
    _, connected = _connect(client)
    assert connected.status_code == 200
    assert connected.json()["authorize_url"].startswith("https://as.example.com/authorize?")
    linked = _callback(client, connected)
    assert linked.status_code == 200
    assert linked.json()["linked"] is True
    assert any(method == "post" and url == "https://as.example.com/token"
               for method, url, _ in peer.calls)
    for _, _, kwargs in peer.calls:
        assert kwargs["allow_redirects"] is False
        assert kwargs["proxies"] == {"http": None, "https": None}


def test_callback_refuses_token_endpoint_that_now_resolves_private(client, peer, dns):
    record, connected = _connect(client)
    assert connected.status_code == 200
    dns["as.example.com"] = ["127.0.0.1"]
    _assert_refused(_callback(client, connected), record)
    assert not any(method == "post" and url == "https://as.example.com/token"
                   for method, url, _ in peer.calls)


def test_revoke_skips_private_endpoint_and_still_deletes(client, peer):
    record = _seed_record(_TENANT, "https://mcp.example.com/mcp")
    tenant_mcp_store.update_record(
        _TENANT, record["id"], state="connected",
        oauth={"access_token": "fixture-access-token", "revocation_endpoint": "https://meta.example.com/revoke"},
    )
    response = client.delete(f"{PREFIX}/{record['id']}")
    assert response.status_code == 200
    assert response.json()["deleted"] is True
    assert tenant_mcp_store.get_record(_TENANT, record["id"]) is None
    assert all(method != "post" for method, _, _ in peer.calls)


def test_health_refuses_private_resolution(client, peer):
    record = _seed_record(_TENANT, "https://internal.example.com/sse")
    response = client.get(f"{PREFIX}/{record['id']}/health")
    assert response.status_code == 200
    assert response.json()["state"] == "error"
    assert all(method != "head" for method, _, _ in peer.calls)


def test_connect_time_guard_refuses_private_peer():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        address = ("127.0.0.1", listener.getsockname()[1])
        with tenant_mcp_egress.public_connect_only():
            with pytest.raises(tenant_mcp_egress.TenantEgressRefused) as exc:
                socket.create_connection(address, timeout=2)
            assert exc.value.reason == "address"
        with socket.create_connection(address, timeout=2):
            accepted, _ = listener.accept()
            accepted.close()
