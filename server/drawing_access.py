"""Same readability as the drawing read route, cached for 60 s (1024 entries)."""
from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from time import monotonic

from starlette.responses import Response

import drawing_identity

LOGGER = logging.getLogger(__name__)
_CACHE_MAX_ENTRIES = 1024
_CACHE_TTL_SECONDS = 60.0
_readability_cache: OrderedDict[tuple[str, str], tuple[float, bool]] = OrderedDict()
_cache_lock = threading.Lock()


def _cache_result(key: tuple[str, str], readable: bool) -> bool:
    with _cache_lock:
        _readability_cache.pop(key, None)
        _readability_cache[key] = (monotonic(), readable)
        while len(_readability_cache) > _CACHE_MAX_ENTRIES:
            _readability_cache.popitem(last=False)
    return readable


def standalone_drawing_readable(tenant_id: str, drawing_id: str) -> bool:
    """same readability as the drawing read route; never reveals whether a foreign drawing exists"""
    try:
        import write_loop  # noqa: F401, PLC0415 - makes the store importable
        import store  # noqa: PLC0415
        from routers import session as drawing_route  # noqa: PLC0415

        try:
            store.sanitize_id(drawing_id)
        except (TypeError, ValueError):
            return False

        key = (str(tenant_id), drawing_id)
        with _cache_lock:
            cached = _readability_cache.get(key)
            if cached is not None:
                if monotonic() - cached[0] < _CACHE_TTL_SECONDS:
                    return cached[1]
                del _readability_cache[key]

        # Match the read route's tenant upload lookup without loading intake.
        backend = write_loop.upload_backend_for_tenant(str(tenant_id))
        try:
            store.load_manifest(backend, str(tenant_id), drawing_id)
        except KeyError:
            pass
        else:
            return _cache_result(key, True)

        if drawing_identity.curated_identity(drawing_id):
            return _cache_result(key, True)

        # Other curated library drawings have no tenant manifest. Keep the
        # canvas route's broker-backed resolution as the fallback predicate.
        view = drawing_route.session(dwg=drawing_id, tenant=tenant_id)
    except Exception as exc:  # noqa: BLE001 - storage failures deny access
        # Exception messages and tracebacks may contain drawing contents.
        LOGGER.warning("standalone drawing read failed (%s)", type(exc).__name__)
        return False
    if isinstance(view, Response):
        if view.status_code >= 500:
            LOGGER.warning("standalone drawing read failed (HTTP %s)", view.status_code)
            return False
        return _cache_result(key, 200 <= view.status_code < 300)
    return _cache_result(key, isinstance(view, dict) and "intake" in view)
