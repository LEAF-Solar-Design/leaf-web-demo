"""Scope access to the String Sizer, which lives on Layer 1's api.leafdesign.ai.

This grants nothing while an operator handler is armed. It covers only the
calling context; a raw thread started inside does not inherit it on CPython
3.13. Deliberate in-process evasion remains the guard's named residual.
"""
import contextlib
import contextvars
import re
import urllib.parse

STRING_SIZER_ROUTES = {"api.leafdesign.ai": "/string-length"}
_host = contextvars.ContextVar("leaf_string_sizer_egress_host", default=None)


def sizer_route_host(url) -> str | None:
    """Return the host only for an approved HTTPS String Sizer route."""
    try:
        if not isinstance(url, str):
            return None
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme != "https" or parsed.username is not None
                or parsed.password is not None or parsed.port not in (None, 443)
                or parsed.fragment):
            return None
        host = (parsed.hostname or "").lower()
        prefix = STRING_SIZER_ROUTES.get(host)
        if prefix is None or re.fullmatch(
                re.escape(prefix) + r"(/[A-Za-z0-9_-]+)*", parsed.path) is None:
            return None
        return host
    except Exception:
        return None


@contextlib.contextmanager
def string_sizer_egress(url):
    host = sizer_route_host(url)
    if host is None:
        yield
        return
    token = _host.set(host)
    try:
        yield
    finally:
        _host.reset(token)


def exempt_host() -> str | None:
    return _host.get()
