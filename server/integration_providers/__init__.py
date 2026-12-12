"""Shared, server-only provider boundary."""
import json
import re
import time
import threading
from contextvars import ContextVar, copy_context
from functools import wraps
from contextlib import contextmanager
from urllib.parse import urlsplit

import requests
import tenant_mcp_egress as egress

MAX = 65536
RESPONSE = 4 * MAX
_deadline = ContextVar("integration_deadline", default=None)
_slots = threading.BoundedSemaphore(16)


class Failure(Exception):
    def __init__(self, code="invalid_arguments"):
        self.code = code
        super().__init__(code)


def require(condition, code="invalid_arguments"):
    if not condition:
        raise Failure(code)


def bounded(fn):
    """Bound caller latency even when OS DNS or a slow HTTP header blocks requests.

    Only wrap pure network work. Timed out workers keep their slot until exit,
    cannot persist results, and check the shared deadline before another send.
    """
    @wraps(fn)
    def run(*args, **kwargs):
        if _deadline.get() is not None:
            return fn(*args, **kwargs)
        end = time.monotonic() + 15
        finished = threading.Event()
        output = []

        def work():
            _deadline.set(end)
            try:
                output.append(fn(*args, **kwargs))
            except Failure as exc:
                output.append(Failure(exc.code))
            except Exception:
                output.append(Failure("upstream_unavailable"))
            finally:
                _slots.release()
                finished.set()

        require(_slots.acquire(blocking=False), "upstream_unavailable")
        try:
            threading.Thread(target=copy_context().run, args=(work,), daemon=True).start()
        except Exception:
            _slots.release()
            raise Failure("upstream_unavailable") from None
        require(finished.wait(max(0, end - time.monotonic())) and output, "upstream_unavailable")
        if isinstance(output[0], Failure):
            raise output[0] from None
        return output[0]
    return run


def provider(kind):
    from . import rest_api, mcp_remote
    require(kind in ("rest_api", "mcp_remote"))
    return rest_api if kind == "rest_api" else mcp_remote


def size(value):
    try:
        return len(json.dumps(value, separators=(",", ":"), allow_nan=False))
    except Exception:
        raise Failure() from None


def decode(raw, code="upstream_error"):
    def pairs(items):
        result = dict(items)
        require(len(items) == len(result), code)
        return result
    try:
        result = json.loads(raw.decode("utf8"), object_pairs_hook=pairs)
        json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
        return result
    except Exception:
        raise Failure(code) from None


def canonical(value, limit=64):
    return (isinstance(value, str) and 0 < len(value) <= limit
            and bool(re.fullmatch("[a-z0-9]+(?:-[a-z0-9]+)*", value)))


def schema_ok(schema):
    return (isinstance(schema, dict) and schema.get("type") == "object"
            and isinstance(schema.get("properties", {}), dict)
            and isinstance(schema.get("required", []), list)
            and all(isinstance(k, str) for k in schema.get("required", []))
            and size(schema) <= 2048)


def effect(read, config):
    if not read:
        return "external_write"
    return "external_read" if config.get("require_approval_for_reads") else "read"


@bounded
def check_url(url):
    try:
        require(isinstance(url, str) and re.fullmatch(r"[!-~]{1,2048}", url))
        require(not any(c in url for c in "\\?#") and "%" not in urlsplit(url).netloc)
        require(re.fullmatch("[a-z0-9.:-]{1,253}", urlsplit(url).hostname or ""))
        egress.check_outbound_url(url)
        return urlsplit(url).hostname
    except Exception:
        raise Failure("egress_refused") from None


def protect(value, secret):
    if secret is None:
        return
    tokens = ([secret.get(k) for k in ("access_token", "refresh_token", "client_secret")]
              if isinstance(secret, dict) else [secret])
    tokens = [t for t in tokens if t]

    def scan(item):
        if isinstance(item, dict):
            for k, v in item.items():
                scan(k)
                scan(v)
        elif isinstance(item, (list, tuple)):
            for v in item:
                scan(v)
        elif isinstance(item, bytes):
            require(not any(t.encode() in item for t in tokens), "upstream_credential_reflected")
        else:
            require(not any(t in str(item) for t in tokens), "upstream_credential_reflected")
    scan(value)


def auth_headers(config, secret):
    mode = config["auth_type"]
    if mode == "none":
        require(secret is None)
        return {}
    if mode == "oauth2":
        require(isinstance(secret, dict), "credential_unavailable")
        secret = secret.get("access_token")
    require(isinstance(secret, str) and re.fullmatch(r"[!-~]{1,8192}", secret), "credential_unavailable")
    if mode == "api_key":
        return {"X-API-Key": secret}
    require(mode in ("bearer", "oauth2"))
    return {"Authorization": "Bearer " + secret}


class Budget:
    def __init__(self):
        self.end = _deadline.get() or time.monotonic() + 15
        self.remaining = RESPONSE

    def timeout(self):
        left = self.end - time.monotonic()
        require(left > 0, "upstream_unavailable")
        return left


@contextmanager
def request(method, url, budget, *, secret=None, headers=None, **kwargs):
    """Reject redirects before requests can drain a redirect body into memory."""
    def guard(response, **_):
        try:
            budget.timeout()
            protect(dict(response.headers), secret)
            if hasattr(response.raw, "headers"):
                protect(list(response.raw.headers.items()), secret)
            require(not 300 <= response.status_code < 400, "upstream_error")
            require(response.headers.get("Content-Encoding", "identity").lower() == "identity", "upstream_error")
            length = response.headers.get("Content-Length", "0")
            require(length.isdigit() and int(length) <= budget.remaining, "response_too_large")
            return response
        except Exception:
            response.close()
            raise

    try:
        check_url(url)
        with egress.public_connect_only(), requests.Session() as session:
            session.trust_env = False
            session.headers["Accept-Encoding"] = "identity"
            with session.request(method, url, headers=headers, timeout=budget.timeout(), stream=True,
                                 allow_redirects=False, hooks={"response": guard}, **kwargs) as resp:
                if not 200 <= resp.status_code < 300:
                    raw = read(resp, budget, secret)
                    if secret is not None:
                        protect(decode(raw), secret)
                    raise Failure("upstream_error")
                yield resp
    except Failure:
        raise
    except egress.TenantEgressRefused:
        raise Failure("egress_refused") from None
    except Exception:
        raise Failure("upstream_unavailable") from None


def read(resp, budget, secret=None, *, sse=False):
    body = bytearray()
    for chunk in resp.iter_content(chunk_size=1 if sse else 4096):
        budget.timeout()
        budget.remaining -= len(chunk)
        require(budget.remaining >= 0, "response_too_large")
        body.extend(chunk)
        if sse and body.endswith((b"\n\n", b"\r\n\r\n")):
            if any(line.startswith(b"data:") for line in body.splitlines()):
                break
            protect(bytes(body), secret)
            body.clear()
    budget.timeout()
    protect(bytes(body), secret)
    return bytes(body)


def result(value, secret):
    protect(value, secret)
    require(size(value) <= RESPONSE, "response_too_large")
    return value
