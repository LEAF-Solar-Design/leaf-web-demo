"""Public-only tenant MCP egress, including a connect-time rebinding guard.

Mirrors harness/src/vendor/mushy-author/ports/impl/mcpNetworkPolicy.ts
(Teredo is refused outright). Fails closed on anything malformed or
unresolvable. An egress proxy, if ever configured, is bypassed on purpose:
callers pass proxies that disable environment proxies.
"""
from __future__ import annotations

import contextlib
import contextvars
import ipaddress
import socket
import sys
from typing import Iterator
from urllib.parse import SplitResult, urlsplit


class TenantEgressRefused(RuntimeError):
    def __init__(self, reason: str):
        assert reason in ("scheme", "host", "address", "resolution")
        self.reason = reason
        super().__init__(f"tenant_egress_refused: {reason}")


_IPV4_BLOCKS = tuple(ipaddress.ip_network(block) for block in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
    "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24",
    "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
))
_IPV6_EMBEDDED = tuple(ipaddress.ip_network(block) for block in (
    "::ffff:0:0/96", "::/96", "64:ff9b::/96",
))
_IPV6_GLOBAL = ipaddress.ip_network("2000::/3")
_IPV6_BLOCKS = tuple(ipaddress.ip_network(block) for block in (
    "2001::/23", "2001:db8::/32", "2002::/16", "3ffe::/16", "3fff::/20",
))


def is_public_address(address: str) -> bool:
    address = address.strip("[]")
    if "%" in address:
        return False
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    if parsed.version == 4:
        return not any(parsed in block for block in _IPV4_BLOCKS)
    if int(parsed) in (0, 1):
        return False
    if any(parsed in block for block in _IPV6_EMBEDDED):
        return is_public_address(str(ipaddress.IPv4Address(int(parsed) & 0xffffffff)))
    return parsed in _IPV6_GLOBAL and not any(parsed in block for block in _IPV6_BLOCKS)


_getaddrinfo = socket.getaddrinfo


def _parse_url(url: str, *, browser: bool = False) -> SplitResult:
    if not isinstance(url, str) or (not browser and len(url) > 2048):
        raise TenantEgressRefused("scheme")
    try:
        parsed = urlsplit(url)
    except ValueError:
        raise TenantEgressRefused("host") from None
    if parsed.scheme.lower() != "https":
        raise TenantEgressRefused("scheme")
    if len(url) > 2048:
        raise TenantEgressRefused("host")
    try:
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise TenantEgressRefused("host")
        parsed.port
    except ValueError:
        raise TenantEgressRefused("host") from None
    return parsed


def check_outbound_url(url: str) -> None:
    parsed = _parse_url(url)
    host = parsed.hostname
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if "." not in host or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            raise TenantEgressRefused("host")
    else:
        if not is_public_address(host):
            raise TenantEgressRefused("address")
    try:
        answers = _getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise TenantEgressRefused("resolution") from None
    if not answers:
        raise TenantEgressRefused("resolution")
    if any(not is_public_address(answer[4][0]) for answer in answers):
        raise TenantEgressRefused("address")


def check_browser_url(url: str) -> None:
    parsed = _parse_url(url, browser=True)
    if parsed.fragment:
        raise TenantEgressRefused("host")


_public_only: contextvars.ContextVar[bool] = contextvars.ContextVar("tenant_mcp_public_only", default=False)
_installed = False


def _audit_hook(event: str, args: tuple) -> None:
    if event != "socket.connect" or not _public_only.get():
        return
    address = args[1] if len(args) > 1 else None
    if not isinstance(address, tuple) or not address:
        return
    host = address[0]
    if isinstance(host, bytes):
        host = host.decode("ascii", errors="replace")
    if isinstance(host, str) and not is_public_address(host):
        raise TenantEgressRefused("address")


def _install_audit_hook() -> None:
    global _installed
    if _installed:
        return
    sys.addaudithook(_audit_hook)
    _installed = True


_install_audit_hook()


@contextlib.contextmanager
def public_connect_only() -> Iterator[None]:
    token = _public_only.set(True)
    try:
        yield
    finally:
        _public_only.reset(token)


NO_PROXIES = {"http": None, "https": None}
